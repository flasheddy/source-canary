"""Deterministic output models, report rendering, and atomic artifact writers."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from source_canary.db import DriftEventRow, ProbeRunRow
from source_canary.evaluator import DriftType, Severity, SourceState
from source_canary.models import CanaryConfig, FieldSpec, SourceProfile, TierSpec

SCHEMA_VERSION = "1.0"

type Readiness = Literal["ok", "caution", "blocked"]

_HEALTH_HEADER = (
    "| Slug | Kind | Status | Readiness | Tier | Items | Bounds (min/warn/max) "
    "| HTTP | 304 | Skeleton Hash (short) | Checked At |"
)
_HEALTH_SEPARATOR = "| " + " | ".join(["---"] * 11) + " |"
_COVERAGE_HEADER = "| Slug | Field | Coverage | Requirement |"
_COVERAGE_SEPARATOR = "| " + " | ".join(["---"] * 4) + " |"


class _OutputModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class SourceLastState(_OutputModel):
    """The latest persisted probe state for one configured source."""

    run_id: int
    status: SourceState
    preflight_readiness: Readiness
    active_tier: int | None
    active_selector: str | None
    checked_at: str
    http_status: int | None
    not_modified: bool
    latency_ms: int
    item_count: int
    field_coverage: dict[str, float]
    skeleton_hash: str | None
    baseline_skeleton_hash: str | None
    error_message: str | None


class SourceManifestEntry(_OutputModel):
    """One configured source and its active contract and latest state."""

    slug: str
    name: str
    url: str
    kind: Literal["html", "json"]
    enabled: bool
    items_mode: Literal["objects", "columnar"]
    preflight_readiness: Readiness
    bounds: dict[str, int]
    tiers: list[TierSpec]
    fields: list[FieldSpec]
    last_state: SourceLastState | None


class SourcesManifest(_OutputModel):
    """The ``out/sources.json`` pre-flight contract manifest."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    generated_at: str
    summary: dict[str, int]
    sources: list[SourceManifestEntry]


class DriftEventRecord(_OutputModel):
    """A deduplicated drift event as exposed by ``out/changes.json``."""

    event_id: int
    run_id: int
    slug: str
    detected_at: str
    severity: Severity
    drift_type: DriftType
    previous_status: SourceState | None
    current_status: SourceState
    previous_skeleton_hash: str | None
    current_skeleton_hash: str | None
    previous_tier: int | None
    current_tier: int | None
    added_paths: list[str]
    removed_paths: list[str]
    details: str


class ChangesFeed(_OutputModel):
    """The ``out/changes.json`` drift and state-change feed."""

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    generated_at: str
    report_date: str
    total_events: int = Field(ge=0)
    events: list[DriftEventRecord]


def build_sources_manifest(
    config: CanaryConfig,
    latest_runs: Mapping[str, ProbeRunRow | None],
    baseline_runs: Mapping[str, ProbeRunRow | None],
    *,
    generated_at: str,
) -> SourcesManifest:
    """Build a slug-ordered manifest for every configured source."""
    summary = {
        "total": len(config.sources),
        "healthy": 0,
        "changed": 0,
        "degraded": 0,
        "broken": 0,
        "unavailable": 0,
        "unprobed": 0,
    }
    entries: list[SourceManifestEntry] = []

    for slug in sorted(config.sources):
        profile = config.sources[slug]
        latest = latest_runs.get(slug)
        baseline = baseline_runs.get(slug)
        if latest is None:
            summary["unprobed"] += 1
            last_state = None
        else:
            summary[latest.status] += 1
            last_state = _source_last_state(profile, latest, baseline)

        entries.append(
            SourceManifestEntry(
                slug=slug,
                name=profile.name,
                url=profile.url,
                kind=profile.kind,
                enabled=profile.enabled,
                items_mode=profile.items_mode,
                preflight_readiness=_readiness(latest.status if latest is not None else None),
                bounds={
                    "min_items": profile.min_items,
                    "warn_low_items": profile.warn_low_items,
                    "max_items": profile.max_items,
                },
                tiers=list(profile.tiers),
                fields=list(profile.fields),
                last_state=last_state,
            )
        )

    return SourcesManifest(
        generated_at=generated_at,
        summary=summary,
        sources=entries,
    )


def build_changes_feed(
    events: Sequence[DriftEventRow],
    *,
    generated_at: str,
    report_date: str,
) -> ChangesFeed:
    """Build a deduplicated, ``event_id``-ordered drift feed."""
    unique: dict[int, DriftEventRow] = {}
    for event in events:
        unique.setdefault(event.event_id, event)

    records = [
        DriftEventRecord(
            event_id=event.event_id,
            run_id=event.run_id,
            slug=event.slug,
            detected_at=event.detected_at,
            severity=event.severity,
            drift_type=event.drift_type,
            previous_status=event.previous_status,
            current_status=event.current_status,
            previous_skeleton_hash=event.previous_skeleton_hash,
            current_skeleton_hash=event.current_skeleton_hash,
            previous_tier=event.previous_tier,
            current_tier=event.current_tier,
            added_paths=list(event.added_paths),
            removed_paths=list(event.removed_paths),
            details=event.details,
        )
        for event in (unique[event_id] for event_id in sorted(unique))
    ]

    return ChangesFeed(
        generated_at=generated_at,
        report_date=report_date,
        total_events=len(records),
        events=records,
    )


def render_report(
    manifest: SourcesManifest,
    events: Sequence[DriftEventRow],
    *,
    report_date: str,
    generated_at: str,
) -> str:
    """Render the deterministic daily Markdown observability report."""
    filtered = sorted(
        (event for event in events if event.detected_at[:10] == report_date),
        key=lambda event: event.event_id,
    )
    summary = manifest.summary
    lines: list[str] = [
        f"# Source Canary Daily Report: {report_date}",
        "",
        "## Batch Summary",
        "",
        f"- Report Date: {report_date}",
        f"- Generated At: {generated_at}",
        f"- Overall Status: {_overall_status(manifest)}",
        f"- Total Sources: {summary.get('total', 0)}",
        f"- healthy: {summary.get('healthy', 0)}",
        f"- changed: {summary.get('changed', 0)}",
        f"- degraded: {summary.get('degraded', 0)}",
        f"- broken: {summary.get('broken', 0)}",
        f"- unavailable: {summary.get('unavailable', 0)}",
        f"- unprobed: {summary.get('unprobed', 0)}",
        "",
        "## Source Health Matrix",
        "",
        _HEALTH_HEADER,
        _HEALTH_SEPARATOR,
    ]
    lines.extend(_health_row(entry) for entry in manifest.sources)

    lines.extend(
        [
            "",
            "## Field Coverage",
            "",
            _COVERAGE_HEADER,
            _COVERAGE_SEPARATOR,
        ]
    )
    for entry in manifest.sources:
        lines.extend(_coverage_rows(entry))

    lines.extend(["", "## Drift & Incident Log", ""])
    if not filtered:
        lines.append(f"No drift events recorded for {report_date}.")
    else:
        entries_by_slug = {entry.slug: entry for entry in manifest.sources}
        for index, event in enumerate(filtered):
            if index:
                lines.append("")
            lines.extend(_event_section(event, entries_by_slug.get(event.slug)))

    return "\n".join(lines) + "\n"


def write_sources_json(manifest: SourcesManifest, out_dir: str | Path) -> Path:
    """Atomically write ``sources.json`` beneath ``out_dir``."""
    content = json.dumps(manifest.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    return _atomic_write(Path(out_dir) / "sources.json", content)


def write_changes_json(feed: ChangesFeed, out_dir: str | Path) -> Path:
    """Atomically write ``changes.json`` beneath ``out_dir``."""
    content = json.dumps(feed.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    return _atomic_write(Path(out_dir) / "changes.json", content)


def write_report(markdown: str, out_dir: str | Path, report_date: str) -> Path:
    """Atomically write ``reports/YYYY-MM-DD.md`` beneath ``out_dir``."""
    _validate_report_date(report_date)
    return _atomic_write(Path(out_dir) / "reports" / f"{report_date}.md", markdown)


def _readiness(status: SourceState | None) -> Readiness:
    if status in ("healthy", "changed"):
        return "ok"
    if status == "degraded":
        return "caution"
    return "blocked"


def _source_last_state(
    profile: SourceProfile,
    latest: ProbeRunRow,
    baseline: ProbeRunRow | None,
) -> SourceLastState:
    active_tier = None if latest.status in ("broken", "unavailable") else latest.matched_tier
    return SourceLastState(
        run_id=latest.run_id,
        status=latest.status,
        preflight_readiness=_readiness(latest.status),
        active_tier=active_tier,
        active_selector=_active_selector(profile, active_tier),
        checked_at=latest.checked_at,
        http_status=latest.http_status,
        not_modified=latest.not_modified,
        latency_ms=latest.latency_ms,
        item_count=latest.item_count,
        field_coverage=_ordered_coverage(profile, latest.field_coverage),
        skeleton_hash=latest.skeleton_hash,
        baseline_skeleton_hash=None if baseline is None else baseline.skeleton_hash,
        error_message=latest.error_message,
    )


def _active_selector(profile: SourceProfile, active_tier: int | None) -> str | None:
    if active_tier is None:
        return None
    for tier in profile.tiers:
        if tier.tier == active_tier:
            return tier.selector
    return None


def _ordered_coverage(
    profile: SourceProfile,
    coverage: Mapping[str, float],
) -> dict[str, float]:
    ordered: dict[str, float] = {}
    for field in profile.fields:
        if field.name in coverage:
            ordered[field.name] = float(coverage[field.name])
    for name in sorted(set(coverage) - set(ordered)):
        ordered[name] = float(coverage[name])
    return ordered


def _health_row(entry: SourceManifestEntry) -> str:
    state = entry.last_state
    bounds = entry.bounds
    bounds_text = f"{bounds['min_items']}/{bounds['warn_low_items']}/{bounds['max_items']}"
    if state is None:
        values = [
            entry.slug,
            entry.kind,
            "unprobed",
            entry.preflight_readiness,
            "-",
            "-",
            bounds_text,
            "-",
            "-",
            "-",
            "-",
        ]
    else:
        values = [
            entry.slug,
            entry.kind,
            state.status,
            entry.preflight_readiness,
            _text(state.active_tier),
            str(state.item_count),
            bounds_text,
            _text(state.http_status),
            "yes" if state.not_modified else "no",
            _short_hash(state.skeleton_hash),
            state.checked_at,
        ]
    return "| " + " | ".join(_cell(value) for value in values) + " |"


def _coverage_rows(entry: SourceManifestEntry) -> list[str]:
    state = entry.last_state
    rows: list[str] = []
    for field in entry.fields:
        coverage = "-" if state is None else _percentage(state.field_coverage.get(field.name, 0.0))
        requirement = "required" if field.required else "optional"
        values = [entry.slug, field.name, coverage, requirement]
        rows.append("| " + " | ".join(_cell(value) for value in values) + " |")
    return rows


def _event_section(
    event: DriftEventRow,
    entry: SourceManifestEntry | None,
) -> list[str]:
    selector = _event_selector(entry, event.current_tier)
    return [
        f"### Event {event.event_id}: {_inline(event.slug)} - {event.drift_type}",
        "",
        f"- run_id: {event.run_id}",
        f"- detected_at: {event.detected_at}",
        f"- severity: {event.severity}",
        f"- status: {_text(event.previous_status)} -> {event.current_status}",
        f"- previous_tier: {_text(event.previous_tier)}",
        f"- current_tier: {_text(event.current_tier)}",
        f"- active_selector: {_inline(selector) if selector is not None else 'null'}",
        f"- Previous Skeleton Hash (`previous_skeleton_hash`): "
        f"{_inline(event.previous_skeleton_hash)}",
        f"- Current Skeleton Hash (`current_skeleton_hash`): "
        f"{_inline(event.current_skeleton_hash)}",
        f"- Added Paths (`added_paths`): {json.dumps(list(event.added_paths), ensure_ascii=False)}",
        f"- Removed Paths (`removed_paths`): "
        f"{json.dumps(list(event.removed_paths), ensure_ascii=False)}",
        f"- details: {_inline(event.details)}",
    ]


def _event_selector(entry: SourceManifestEntry | None, tier: int | None) -> str | None:
    if entry is None or tier is None:
        return None
    for spec in entry.tiers:
        if spec.tier == tier:
            return spec.selector
    return None


def _overall_status(manifest: SourcesManifest) -> str:
    enabled = [entry for entry in manifest.sources if entry.enabled]
    if any(entry.last_state is None for entry in enabled):
        return "blocked"
    if any(
        entry.last_state is not None and entry.last_state.status in ("broken", "unavailable")
        for entry in enabled
    ):
        return "blocked"
    if any(
        entry.last_state is not None and entry.last_state.status == "degraded" for entry in enabled
    ):
        return "caution"
    return "ok"


def _percentage(value: float) -> str:
    return f"{float(value) * 100:.1f}%"


def _short_hash(value: str | None) -> str:
    return "-" if value is None else value[:12]


def _text(value: object) -> str:
    return "null" if value is None else str(value)


def _inline(value: object) -> str:
    return _text(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _cell(value: object) -> str:
    return _inline(value).replace("|", "\\|")


def _validate_report_date(report_date: str) -> None:
    try:
        parsed = date.fromisoformat(report_date)
    except ValueError as exc:
        raise ValueError("report_date must be an ISO date in YYYY-MM-DD form") from exc
    if parsed.isoformat() != report_date:
        raise ValueError("report_date must be an ISO date in YYYY-MM-DD form")


def _atomic_write(target: Path, content: str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        _require_temporary_path(temporary_path).replace(target)
    except BaseException:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)
        raise
    return target


def _require_temporary_path(path: Path | None) -> Path:
    """Return the initialized temporary path or fail the atomic-write contract."""
    if path is None:
        raise RuntimeError("temporary file path was not initialized before replace")
    return path


__all__ = [
    "SCHEMA_VERSION",
    "ChangesFeed",
    "DriftEventRecord",
    "Readiness",
    "SourceLastState",
    "SourceManifestEntry",
    "SourcesManifest",
    "build_changes_feed",
    "build_sources_manifest",
    "render_report",
    "write_changes_json",
    "write_report",
    "write_sources_json",
]

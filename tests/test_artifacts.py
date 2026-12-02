"""Offline tests for deterministic artifact models, rendering, and atomic writers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

import source_canary.artifacts as artifacts
from source_canary.artifacts import (
    SourcesManifest,
    build_changes_feed,
    build_sources_manifest,
    render_report,
    write_changes_json,
    write_report,
    write_sources_json,
)
from source_canary.db import DriftEventRow, ProbeRunRow
from source_canary.evaluator import DriftType, Severity, SourceState
from source_canary.models import CanaryConfig, FieldSpec, Settings, SourceProfile, TierSpec

GENERATED_AT = "2026-01-02T03:04:05Z"
REPORT_DATE = "2026-01-02"
HEALTH_HEADER = (
    "| Slug | Kind | Status | Readiness | Tier | Items | Bounds (min/warn/max) "
    "| HTTP | 304 | Skeleton Hash (short) | Checked At |"
)


def _profile(
    name: str,
    *,
    enabled: bool = True,
    tiers: tuple[TierSpec, ...] | None = None,
    fields: tuple[FieldSpec, ...] | None = None,
) -> SourceProfile:
    return SourceProfile(
        name=name,
        url=f"https://example.com/{name}",
        kind="json",
        enabled=enabled,
        items_mode="objects",
        min_items=2,
        warn_low_items=5,
        max_items=50,
        tiers=(TierSpec(tier=1, selector="results", description="Primary results array"),)
        if tiers is None
        else tiers,
        fields=(
            FieldSpec(name="title", selector="title", field_type="string", required=True),
            FieldSpec(name="notes", selector="notes", field_type="string", required=False),
        )
        if fields is None
        else fields,
    )


def _config(*slugs: str) -> CanaryConfig:
    return CanaryConfig(
        settings=Settings(user_agent="source-canary-test/1.0", allowed_hosts=("example.com",)),
        sources={slug: _profile(slug) for slug in slugs},
    )


def _run(
    slug: str,
    *,
    run_id: int = 1,
    status: SourceState = "healthy",
    checked_at: str = "2026-01-02T02:00:00Z",
    http_status: int | None = 200,
    not_modified: bool = False,
    matched_tier: int | None = 1,
    item_count: int = 20,
    field_coverage: Mapping[str, float] | None = None,
    skeleton_hash: str | None = "a" * 64,
    error_message: str | None = None,
) -> ProbeRunRow:
    return ProbeRunRow(
        run_id=run_id,
        slug=slug,
        checked_at=checked_at,
        status=status,
        http_status=http_status,
        latency_ms=12,
        response_bytes=0 if not_modified else 512,
        not_modified=not_modified,
        etag=None,
        last_modified=None,
        matched_tier=matched_tier,
        item_count=item_count,
        field_coverage={} if field_coverage is None else field_coverage,
        skeleton_hash=skeleton_hash,
        skeleton_paths=("title:str",),
        error_message=error_message,
    )


def _event(
    event_id: int,
    *,
    slug: str = "alpha",
    detected_at: str = "2026-01-02T02:05:00Z",
    severity: Severity = "critical",
    drift_type: DriftType = "skeleton_changed",
    previous_status: SourceState | None = "healthy",
    current_status: SourceState = "changed",
    previous_skeleton_hash: str | None = "b" * 64,
    current_skeleton_hash: str | None = "c" * 64,
    previous_tier: int | None = 1,
    current_tier: int | None = 2,
    added_paths: tuple[str, ...] = ("field:title:h2.text",),
    removed_paths: tuple[str, ...] = ("field:notes:p.text",),
    details: str = "Skeleton changed",
) -> DriftEventRow:
    return DriftEventRow(
        event_id=event_id,
        run_id=event_id,
        slug=slug,
        detected_at=detected_at,
        severity=severity,
        drift_type=drift_type,
        previous_status=previous_status,
        current_status=current_status,
        previous_skeleton_hash=previous_skeleton_hash,
        current_skeleton_hash=current_skeleton_hash,
        previous_tier=previous_tier,
        current_tier=current_tier,
        added_paths=added_paths,
        removed_paths=removed_paths,
        details=details,
    )


def _simple_manifest() -> SourcesManifest:
    return build_sources_manifest(
        _config("alpha"),
        {"alpha": _run("alpha", field_coverage={"title": 1.0, "notes": 0.5})},
        {},
        generated_at=GENERATED_AT,
    )


def test_manifest_ordering_schema_version_and_summary_counts() -> None:
    config = _config("zulu", "alpha", "mike")

    manifest = build_sources_manifest(
        config,
        {
            "alpha": _run("alpha", run_id=2, status="degraded"),
            "mike": None,
            "zulu": _run("zulu", run_id=3, status="healthy"),
        },
        {},
        generated_at=GENERATED_AT,
    )

    assert manifest.schema_version == "1.0"
    assert manifest.generated_at == GENERATED_AT
    assert [entry.slug for entry in manifest.sources] == ["alpha", "mike", "zulu"]
    assert manifest.summary == {
        "total": 3,
        "healthy": 1,
        "changed": 0,
        "degraded": 1,
        "broken": 0,
        "unavailable": 0,
        "unprobed": 1,
    }


def test_unprobed_source_has_null_last_state_and_blocked_readiness() -> None:
    manifest = build_sources_manifest(_config("alpha"), {}, {}, generated_at=GENERATED_AT)

    entry = manifest.sources[0]

    assert entry.last_state is None
    assert entry.preflight_readiness == "blocked"
    assert manifest.summary["unprobed"] == 1


def test_disabled_unprobed_source_does_not_block_overall_status() -> None:
    config = CanaryConfig(
        settings=Settings(user_agent="source-canary-test/1.0", allowed_hosts=("example.com",)),
        sources={
            "alpha": _profile("alpha"),
            "beta": _profile("beta", enabled=False),
        },
    )
    manifest = build_sources_manifest(
        config,
        {"alpha": _run("alpha")},
        {},
        generated_at=GENERATED_AT,
    )

    markdown = render_report(
        manifest,
        [],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert "- Overall Status: ok" in markdown
    assert manifest.summary["unprobed"] == 1
    disabled = next(entry for entry in manifest.sources if entry.slug == "beta")
    assert disabled.enabled is False
    assert disabled.last_state is None
    assert disabled.preflight_readiness == "blocked"


@pytest.mark.parametrize(
    ("status", "readiness"),
    [
        ("healthy", "ok"),
        ("changed", "ok"),
        ("degraded", "caution"),
        ("broken", "blocked"),
        ("unavailable", "blocked"),
    ],
)
def test_readiness_mapping(status: SourceState, readiness: str) -> None:
    manifest = build_sources_manifest(
        _config("alpha"),
        {"alpha": _run("alpha", status=status)},
        {},
        generated_at=GENERATED_AT,
    )

    entry = manifest.sources[0]

    assert entry.preflight_readiness == readiness
    assert entry.last_state is not None
    assert entry.last_state.status == status
    assert entry.last_state.preflight_readiness == readiness
    if status in ("broken", "unavailable"):
        assert entry.last_state.active_tier is None
        assert entry.last_state.active_selector is None


def test_active_tier_selector_and_baseline_skeleton_hash() -> None:
    profile = _profile(
        "tiered",
        tiers=(
            TierSpec(tier=1, selector="results", description="Primary results array"),
            TierSpec(tier=2, selector="fallback.results", description="Fallback results array"),
        ),
    )
    config = CanaryConfig(
        settings=Settings(user_agent="source-canary-test/1.0", allowed_hosts=("example.com",)),
        sources={"tiered": profile},
    )
    latest = _run("tiered", run_id=9, matched_tier=2, skeleton_hash="c" * 64)
    baseline = _run("tiered", run_id=4, matched_tier=1, skeleton_hash="b" * 64)

    manifest = build_sources_manifest(
        config,
        {"tiered": latest},
        {"tiered": baseline},
        generated_at=GENERATED_AT,
    )

    state = manifest.sources[0].last_state
    assert state is not None
    assert state.active_tier == 2
    assert state.active_selector == "fallback.results"
    assert state.skeleton_hash == "c" * 64
    assert state.baseline_skeleton_hash == "b" * 64


def test_changes_feed_sorts_deduplicates_and_counts_events() -> None:
    events = [
        _event(3, details="third"),
        _event(1, added_paths=("field:title:h2.text",)),
        _event(2, details="second"),
        _event(1, added_paths=("field:title:h2.text",)),
    ]

    feed = build_changes_feed(
        events,
        generated_at=GENERATED_AT,
        report_date=REPORT_DATE,
    )

    assert feed.schema_version == "1.0"
    assert feed.generated_at == GENERATED_AT
    assert feed.report_date == REPORT_DATE
    assert feed.total_events == 3
    assert [event.event_id for event in feed.events] == [1, 2, 3]
    assert feed.events[0].added_paths == ["field:title:h2.text"]
    assert feed.events[0].removed_paths == ["field:notes:p.text"]


def test_report_contains_summary_health_table_coverage_and_event_details() -> None:
    manifest = _simple_manifest()
    event = _event(7, slug="alpha", details="A required field disappeared")

    markdown = render_report(
        manifest,
        [event],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert "Source Canary" in markdown
    assert REPORT_DATE in markdown
    assert GENERATED_AT in markdown
    assert "- Total Sources: 1" in markdown
    assert "- healthy: 1" in markdown
    assert HEALTH_HEADER in markdown
    assert "| Slug | Field | Coverage | Requirement |" in markdown
    assert "| alpha | title | 100.0% | required |" in markdown
    assert "| alpha | notes | 50.0% | optional |" in markdown
    assert f"Event {event.event_id}" in markdown
    assert event.slug in markdown
    assert event.drift_type in markdown
    assert event.details in markdown
    assert event.added_paths[0] in markdown
    assert event.removed_paths[0] in markdown


def test_report_filters_events_to_requested_date() -> None:
    manifest = _simple_manifest()
    included = _event(1, details="included incident")
    excluded = _event(2, detected_at="2026-01-03T00:00:00Z", details="excluded incident")

    markdown = render_report(
        manifest,
        [included, excluded],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert included.details in markdown
    assert excluded.details not in markdown
    assert "Event 1" in markdown
    assert "Event 2" not in markdown


def test_report_states_when_no_events_recorded() -> None:
    markdown = render_report(
        _simple_manifest(),
        [],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert "No drift events recorded" in markdown


def test_report_uses_twelve_character_skeleton_hash() -> None:
    skeleton_hash = "0123456789abcdef" * 4
    manifest = build_sources_manifest(
        _config("alpha"),
        {"alpha": _run("alpha", skeleton_hash=skeleton_hash)},
        {},
        generated_at=GENERATED_AT,
    )

    markdown = render_report(
        manifest,
        [],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert skeleton_hash[:12] in markdown
    assert skeleton_hash not in markdown


def test_report_escapes_pipe_characters_in_table_cells() -> None:
    normalized = build_sources_manifest(
        _config("left|right"),
        {},
        {},
        generated_at=GENERATED_AT,
    )

    markdown = render_report(
        normalized,
        [],
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert "left\\|right" in markdown
    assert "| left|right |" not in markdown


def test_json_writers_create_valid_files_with_one_trailing_newline(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    manifest = _simple_manifest()
    feed = build_changes_feed(
        [_event(1), _event(2, detected_at="2026-01-03T00:00:00Z")],
        generated_at=GENERATED_AT,
        report_date=REPORT_DATE,
    )

    sources_path = write_sources_json(manifest, out_dir)
    changes_path = write_changes_json(feed, out_dir)

    assert sources_path == out_dir / "sources.json"
    assert changes_path == out_dir / "changes.json"

    sources_text = sources_path.read_text(encoding="utf-8")
    changes_text = changes_path.read_text(encoding="utf-8")
    assert sources_text.endswith("\n")
    assert changes_text.endswith("\n")
    assert not sources_text.endswith("\n\n")
    assert not changes_text.endswith("\n\n")

    sources_data = json.loads(sources_text)
    changes_data = json.loads(changes_text)
    assert sources_data["schema_version"] == "1.0"
    assert [entry["slug"] for entry in sources_data["sources"]] == ["alpha"]
    assert changes_data["total_events"] == 2
    assert changes_data["events"][0]["added_paths"] == ["field:title:h2.text"]


def test_report_writer_creates_dated_report(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    markdown = "# Daily report\n"

    path = write_report(markdown, out_dir, REPORT_DATE)

    assert path == out_dir / "reports" / f"{REPORT_DATE}.md"
    assert path.read_text(encoding="utf-8") == markdown
    assert path.read_text(encoding="utf-8").endswith("\n")


def test_atomic_writer_cleans_up_temporary_file_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    target = out_dir / "sources.json"
    target.write_text("original\n", encoding="utf-8")

    def fail_replace(_source: object, _destination: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(artifacts.os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        write_sources_json(_simple_manifest(), out_dir)

    assert target.read_text(encoding="utf-8") == "original\n"
    assert [path.name for path in out_dir.iterdir()] == [target.name]


def test_atomic_writer_cleans_up_temporary_file_on_base_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "out"

    def interrupt_replace(_source: object, _destination: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(artifacts.os, "replace", interrupt_replace)

    with pytest.raises(KeyboardInterrupt):
        write_sources_json(_simple_manifest(), out_dir)

    assert list(out_dir.iterdir()) == []


def test_repeated_renders_are_deterministic() -> None:
    manifest = _simple_manifest()
    events: Sequence[DriftEventRow] = [_event(2), _event(1, detected_at="2026-01-02T01:00:00Z")]

    first = render_report(
        manifest,
        events,
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )
    second = render_report(
        manifest,
        list(reversed(events)),
        report_date=REPORT_DATE,
        generated_at=GENERATED_AT,
    )

    assert first == second
    assert first.endswith("\n")
    assert not first.endswith("\n\n")

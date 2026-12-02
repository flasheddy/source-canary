"""Row models and JSON column codecs for the version-1 SQLite schema."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from source_canary.db_errors import StorageError
from source_canary.db_schema import DRIFT_TYPES, PAYLOAD_KINDS, SEVERITIES, SOURCE_STATES
from source_canary.evaluator import DriftType, Severity, SourceState

ITEM_COUNT_INSENSITIVE_DRIFT_TYPES = frozenset(
    {"tier_fallback", "optional_field_drop", "schema_validation_failed"}
)


@dataclass(frozen=True, slots=True)
class SourceRow:
    """A fully materialized row from the ``sources`` table."""

    slug: str
    name: str
    url: str
    kind: Literal["html", "json"]
    enabled: bool
    min_items: int
    warn_low_items: int
    max_items: int
    config_hash: str
    last_status: SourceState | None
    last_checked_at: str | None
    baseline_run_id: int | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class SourceRegistration:
    """The source row returned after registration."""

    source: SourceRow


@dataclass(frozen=True, slots=True)
class ProbeRunInsert:
    """The caller-supplied columns of a new ``probe_runs`` row."""

    slug: str
    checked_at: str
    status: SourceState
    http_status: int | None
    latency_ms: int
    response_bytes: int
    not_modified: bool
    etag: str | None
    last_modified: str | None
    matched_tier: int | None
    item_count: int
    field_coverage: Mapping[str, float]
    skeleton_hash: str | None
    skeleton_paths: tuple[str, ...]
    error_message: str | None


@dataclass(frozen=True, slots=True)
class ProbeRunRow:
    """A fully materialized ``probe_runs`` row with parsed JSON columns."""

    run_id: int
    slug: str
    checked_at: str
    status: SourceState
    http_status: int | None
    latency_ms: int
    response_bytes: int
    not_modified: bool
    etag: str | None
    last_modified: str | None
    matched_tier: int | None
    item_count: int
    field_coverage: Mapping[str, float]
    skeleton_hash: str | None
    skeleton_paths: tuple[str, ...]
    error_message: str | None


@dataclass(frozen=True, slots=True)
class DriftEventInsert:
    """The caller-supplied columns of a new ``drift_events`` row."""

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
    added_paths: tuple[str, ...] = ()
    removed_paths: tuple[str, ...] = ()
    details: str = field(kw_only=True)


@dataclass(frozen=True, slots=True)
class DriftEventRow:
    """A fully materialized ``drift_events`` row with parsed JSON columns."""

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
    added_paths: tuple[str, ...]
    removed_paths: tuple[str, ...]
    details: str


def _row_str[T: str](row: sqlite3.Row, column: str, allowed: Container[T] | None = None) -> T:
    """Read a TEXT column as ``T``, validating the stored type and value."""
    value = row[column]
    if not isinstance(value, str):
        raise StorageError(f"stored {column} is not text")
    typed = cast(T, value)
    if allowed is not None and typed not in allowed:
        raise StorageError(f"stored {column} has unexpected value {value!r}")
    return typed


def _row_opt_str[T: str](
    row: sqlite3.Row, column: str, allowed: Container[T] | None = None
) -> T | None:
    """Read a nullable TEXT column as ``T | None``."""
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str):
        raise StorageError(f"stored {column} is not text")
    typed = cast(T, value)
    if allowed is not None and typed not in allowed:
        raise StorageError(f"stored {column} has unexpected value {value!r}")
    return typed


def _row_int(row: sqlite3.Row, column: str) -> int:
    """Read an INTEGER column, validating the stored type."""
    value = row[column]
    if not isinstance(value, int):
        raise StorageError(f"stored {column} is not an integer")
    return value


def _row_opt_int(row: sqlite3.Row, column: str) -> int | None:
    """Read a nullable INTEGER column as ``int | None``."""
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, int):
        raise StorageError(f"stored {column} is not an integer")
    return value


def source_from_row(row: sqlite3.Row) -> SourceRow:
    return SourceRow(
        slug=_row_str(row, "slug"),
        name=_row_str(row, "name"),
        url=_row_str(row, "url"),
        kind=_row_str(row, "kind", PAYLOAD_KINDS),
        enabled=bool(_row_int(row, "enabled")),
        min_items=_row_int(row, "min_items"),
        warn_low_items=_row_int(row, "warn_low_items"),
        max_items=_row_int(row, "max_items"),
        config_hash=_row_str(row, "config_hash"),
        last_status=_row_opt_str(row, "last_status", SOURCE_STATES),
        last_checked_at=_row_opt_str(row, "last_checked_at"),
        baseline_run_id=_row_opt_int(row, "baseline_run_id"),
        updated_at=_row_str(row, "updated_at"),
    )


def probe_run_from_row(row: sqlite3.Row) -> ProbeRunRow:
    return ProbeRunRow(
        run_id=_row_int(row, "run_id"),
        slug=_row_str(row, "slug"),
        checked_at=_row_str(row, "checked_at"),
        status=_row_str(row, "status", SOURCE_STATES),
        http_status=_row_opt_int(row, "http_status"),
        latency_ms=_row_int(row, "latency_ms"),
        response_bytes=_row_int(row, "response_bytes"),
        not_modified=bool(_row_int(row, "not_modified")),
        etag=_row_opt_str(row, "etag"),
        last_modified=_row_opt_str(row, "last_modified"),
        matched_tier=_row_opt_int(row, "matched_tier"),
        item_count=_row_int(row, "item_count"),
        field_coverage=parse_field_coverage(row["field_coverage_json"]),
        skeleton_hash=_row_opt_str(row, "skeleton_hash"),
        skeleton_paths=parse_skeleton_paths(row["skeleton_paths_json"]),
        error_message=_row_opt_str(row, "error_message"),
    )


def drift_event_from_row(row: sqlite3.Row) -> DriftEventRow:
    return DriftEventRow(
        event_id=_row_int(row, "event_id"),
        run_id=_row_int(row, "run_id"),
        slug=_row_str(row, "slug"),
        detected_at=_row_str(row, "detected_at"),
        severity=_row_str(row, "severity", SEVERITIES),
        drift_type=_row_str(row, "drift_type", DRIFT_TYPES),
        previous_status=_row_opt_str(row, "previous_status", SOURCE_STATES),
        current_status=_row_str(row, "current_status", SOURCE_STATES),
        previous_skeleton_hash=_row_opt_str(row, "previous_skeleton_hash"),
        current_skeleton_hash=_row_opt_str(row, "current_skeleton_hash"),
        previous_tier=_row_opt_int(row, "previous_tier"),
        current_tier=_row_opt_int(row, "current_tier"),
        added_paths=parse_drift_paths(row["added_paths_json"], "added_paths_json"),
        removed_paths=parse_drift_paths(row["removed_paths_json"], "removed_paths_json"),
        details=_row_str(row, "details"),
    )


def serialize_field_coverage(coverage: Mapping[str, object]) -> str:
    normalized: dict[str, float] = {}
    for name, value in coverage.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"field coverage for {name!r} must be a number within 0.0..1.0")
        number = float(value)
        if not 0.0 <= number <= 1.0:
            raise ValueError(f"field coverage for {name!r} must be within 0.0..1.0; got {number!r}")
        normalized[name] = float(value)
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def serialize_skeleton_paths(paths: tuple[object, ...]) -> str:
    if any(not isinstance(path, str) for path in paths):
        raise ValueError("skeleton paths must all be strings")
    return json.dumps(list(paths), separators=(",", ":"))


def parse_field_coverage(raw: object) -> Mapping[str, float]:
    if not isinstance(raw, str):
        raise StorageError("stored field_coverage_json is not text")
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StorageError(f"corrupt field_coverage_json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise StorageError("corrupt field_coverage_json: expected a JSON object")

    coverage: dict[str, float] = {}
    for name, value in cast("dict[str, object]", parsed).items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise StorageError(
                f"corrupt field_coverage_json: {name!r} is not a numeric coverage value"
            )
        coverage[name] = float(value)
    return coverage


def parse_skeleton_paths(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise StorageError("stored skeleton_paths_json is not text")
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StorageError(f"corrupt skeleton_paths_json: {exc}") from exc
    if not isinstance(parsed, list):
        raise StorageError("corrupt skeleton_paths_json: expected a JSON array of strings")
    items = cast("list[object]", parsed)
    if any(not isinstance(path, str) for path in items):
        raise StorageError("corrupt skeleton_paths_json: expected a JSON array of strings")
    return tuple(cast("list[str]", items))


def canonical_drift_paths(paths: tuple[object, ...]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for path in paths:
        if not isinstance(path, str):
            raise ValueError("drift event paths must all be strings")
        normalized.add(path)
    return tuple(sorted(normalized))


def serialize_drift_paths(paths: tuple[str, ...]) -> str:
    return json.dumps(list(paths), separators=(",", ":"))


def parse_drift_paths(raw: object, column: str) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise StorageError(f"stored {column} is not text")
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StorageError(f"corrupt {column}: {exc}") from exc
    if not isinstance(parsed, list):
        raise StorageError(f"corrupt {column}: expected a JSON array of strings")
    items = cast("list[object]", parsed)
    if any(not isinstance(path, str) for path in items):
        raise StorageError(f"corrupt {column}: expected a JSON array of strings")
    return tuple(cast("list[str]", items))


def drift_signature_matches(
    latest: DriftEventRow,
    event: DriftEventInsert,
    *,
    added_paths: tuple[str, ...],
    removed_paths: tuple[str, ...],
) -> bool:
    return (
        latest.drift_type == event.drift_type
        and latest.current_status == event.current_status
        and latest.current_tier == event.current_tier
        and latest.current_skeleton_hash == event.current_skeleton_hash
        and canonical_drift_paths(latest.added_paths) == added_paths
        and canonical_drift_paths(latest.removed_paths) == removed_paths
        and _drift_details_match(event.drift_type, latest.details, event.details)
    )


def _drift_details_match(drift_type: DriftType, stored: str, incoming: str) -> bool:
    if drift_type not in ITEM_COUNT_INSENSITIVE_DRIFT_TYPES:
        return stored == incoming
    return _canonical_drift_details(stored) == _canonical_drift_details(incoming)


def _canonical_drift_details(details: str) -> str:
    """Ignore item-count fluctuations when comparing stable-state drift signatures."""
    return re.sub(r"\bitem_count=\d+\b", "item_count=<count>", details)

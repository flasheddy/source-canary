"""Version-1 SQLite schema: DDL, table columns, and select projections.

The DDL below is the single source of truth for the storage contract.  Row
models and queries live in sibling modules and are re-exported from ``db``.
"""

from __future__ import annotations

from typing import Literal

from source_canary.evaluator import DriftType, Severity, SourceState

SCHEMA_VERSION = 1

PAYLOAD_KINDS: tuple[Literal["html", "json"], ...] = ("html", "json")
SOURCE_STATES: tuple[SourceState, ...] = (
    "healthy",
    "changed",
    "degraded",
    "broken",
    "unavailable",
)
SEVERITIES: tuple[Severity, ...] = ("info", "warning", "critical")
DRIFT_TYPES: tuple[DriftType, ...] = (
    "config_changed",
    "skeleton_changed",
    "tier_fallback",
    "cardinality_warning",
    "optional_field_drop",
    "no_tier_match",
    "cardinality_out_of_bounds",
    "schema_validation_failed",
    "parse_error",
    "transport_unavailable",
)

PAYLOAD_KINDS_SQL = ", ".join(f"'{kind}'" for kind in PAYLOAD_KINDS)
SOURCE_STATES_SQL = ", ".join(f"'{state}'" for state in SOURCE_STATES)
SEVERITIES_SQL = ", ".join(f"'{severity}'" for severity in SEVERITIES)
DRIFT_TYPES_SQL = ", ".join(f"'{drift_type}'" for drift_type in DRIFT_TYPES)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS sources (
        slug TEXT NOT NULL PRIMARY KEY,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ({PAYLOAD_KINDS_SQL})),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        min_items INTEGER NOT NULL CHECK (min_items >= 1),
        warn_low_items INTEGER NOT NULL CHECK (warn_low_items >= min_items),
        max_items INTEGER NOT NULL CHECK (max_items >= warn_low_items),
        config_hash TEXT NOT NULL,
        last_status TEXT NULL CHECK (
            last_status IS NULL OR last_status IN ({SOURCE_STATES_SQL})
        ),
        last_checked_at TEXT NULL,
        baseline_run_id INTEGER NULL REFERENCES probe_runs(run_id) ON DELETE SET NULL,
        updated_at TEXT NOT NULL
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS probe_runs (
        run_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        slug TEXT NOT NULL REFERENCES sources(slug) ON DELETE CASCADE,
        checked_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ({SOURCE_STATES_SQL})),
        http_status INTEGER NULL,
        latency_ms INTEGER NOT NULL CHECK (latency_ms >= 0),
        response_bytes INTEGER NOT NULL CHECK (response_bytes >= 0),
        not_modified INTEGER NOT NULL DEFAULT 0 CHECK (not_modified IN (0, 1)),
        etag TEXT NULL,
        last_modified TEXT NULL,
        matched_tier INTEGER NULL CHECK (matched_tier IS NULL OR matched_tier >= 1),
        item_count INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
        field_coverage_json TEXT NOT NULL DEFAULT '{{}}',
        skeleton_hash TEXT NULL,
        skeleton_paths_json TEXT NOT NULL DEFAULT '[]',
        error_message TEXT NULL
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS drift_events (
        event_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES probe_runs(run_id) ON DELETE CASCADE,
        slug TEXT NOT NULL REFERENCES sources(slug) ON DELETE CASCADE,
        detected_at TEXT NOT NULL,
        severity TEXT NOT NULL CHECK (severity IN ({SEVERITIES_SQL})),
        drift_type TEXT NOT NULL CHECK (drift_type IN ({DRIFT_TYPES_SQL})),
        previous_status TEXT NULL,
        current_status TEXT NOT NULL CHECK (current_status IN ({SOURCE_STATES_SQL})),
        previous_skeleton_hash TEXT NULL,
        current_skeleton_hash TEXT NULL,
        previous_tier INTEGER NULL,
        current_tier INTEGER NULL,
        added_paths_json TEXT NOT NULL DEFAULT '[]',
        removed_paths_json TEXT NOT NULL DEFAULT '[]',
        details TEXT NOT NULL
    )
    """,
)

REQUIRED_TABLES = frozenset({"sources", "probe_runs", "drift_events"})

SOURCE_COLUMNS = (
    "slug",
    "name",
    "url",
    "kind",
    "enabled",
    "min_items",
    "warn_low_items",
    "max_items",
    "config_hash",
    "last_status",
    "last_checked_at",
    "baseline_run_id",
    "updated_at",
)

PROBE_RUN_COLUMNS = (
    "run_id",
    "slug",
    "checked_at",
    "status",
    "http_status",
    "latency_ms",
    "response_bytes",
    "not_modified",
    "etag",
    "last_modified",
    "matched_tier",
    "item_count",
    "field_coverage_json",
    "skeleton_hash",
    "skeleton_paths_json",
    "error_message",
)

DRIFT_EVENT_COLUMNS = (
    "event_id",
    "run_id",
    "slug",
    "detected_at",
    "severity",
    "drift_type",
    "previous_status",
    "current_status",
    "previous_skeleton_hash",
    "current_skeleton_hash",
    "previous_tier",
    "current_tier",
    "added_paths_json",
    "removed_paths_json",
    "details",
)

SELECT_SOURCE = "SELECT " + ", ".join(SOURCE_COLUMNS) + " FROM sources"
SELECT_PROBE_RUN = "SELECT " + ", ".join(PROBE_RUN_COLUMNS) + " FROM probe_runs"
SELECT_DRIFT_EVENT = "SELECT " + ", ".join(DRIFT_EVENT_COLUMNS) + " FROM drift_events"

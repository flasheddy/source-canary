"""Offline contract tests for the SQLite storage layer."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from source_canary.db import (
    SCHEMA_VERSION,
    CanaryStore,
    DatabaseSchemaError,
    DatabaseVersionError,
    DriftEventInsert,
    DriftEventRow,
    ProbeRunInsert,
    ProbeRunRow,
    StorageError,
)
from source_canary.evaluator import DriftType, Severity, SourceState
from source_canary.models import FieldSpec, SourceProfile, TierSpec

NOW = "2026-01-02T03:04:05Z"
LATER = "2026-01-02T04:05:06Z"
LATEST = "2026-01-02T05:06:07Z"
DB_FILENAME = "canary.db"

_EXPECTED_SOURCES_SQL = """
CREATE TABLE sources (
    slug TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('html', 'json')),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    min_items INTEGER NOT NULL CHECK (min_items >= 1),
    warn_low_items INTEGER NOT NULL CHECK (warn_low_items >= min_items),
    max_items INTEGER NOT NULL CHECK (max_items >= warn_low_items),
    config_hash TEXT NOT NULL,
    last_status TEXT NULL CHECK (
        last_status IS NULL OR last_status IN (
            'healthy', 'changed', 'degraded', 'broken', 'unavailable'
        )
    ),
    last_checked_at TEXT NULL,
    baseline_run_id INTEGER NULL REFERENCES probe_runs(run_id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
)
"""

_EXPECTED_PROBE_RUNS_SQL = """
CREATE TABLE probe_runs (
    run_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL REFERENCES sources(slug) ON DELETE CASCADE,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable')
    ),
    http_status INTEGER NULL,
    latency_ms INTEGER NOT NULL CHECK (latency_ms >= 0),
    response_bytes INTEGER NOT NULL CHECK (response_bytes >= 0),
    not_modified INTEGER NOT NULL DEFAULT 0 CHECK (not_modified IN (0, 1)),
    etag TEXT NULL,
    last_modified TEXT NULL,
    matched_tier INTEGER NULL CHECK (matched_tier IS NULL OR matched_tier >= 1),
    item_count INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    field_coverage_json TEXT NOT NULL DEFAULT '{}',
    skeleton_hash TEXT NULL,
    skeleton_paths_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NULL
)
"""

_EXPECTED_DRIFT_EVENTS_SQL = """
CREATE TABLE drift_events (
    event_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES probe_runs(run_id) ON DELETE CASCADE,
    slug TEXT NOT NULL REFERENCES sources(slug) ON DELETE CASCADE,
    detected_at TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    drift_type TEXT NOT NULL CHECK (
        drift_type IN (
            'config_changed', 'skeleton_changed', 'tier_fallback',
            'cardinality_warning', 'optional_field_drop', 'no_tier_match',
            'cardinality_out_of_bounds', 'schema_validation_failed',
            'parse_error', 'transport_unavailable'
        )
    ),
    previous_status TEXT NULL,
    current_status TEXT NOT NULL CHECK (
        current_status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable')
    ),
    previous_skeleton_hash TEXT NULL,
    current_skeleton_hash TEXT NULL,
    previous_tier INTEGER NULL,
    current_tier INTEGER NULL,
    added_paths_json TEXT NOT NULL DEFAULT '[]',
    removed_paths_json TEXT NOT NULL DEFAULT '[]',
    details TEXT NOT NULL
)
"""


def _profile(*, name: str = "Example", max_items: int = 10) -> SourceProfile:
    return SourceProfile(
        name=name,
        url="https://example.com/data.json",
        kind="json",
        min_items=1,
        warn_low_items=2,
        max_items=max_items,
        tiers=(TierSpec(tier=1, selector="results", description="primary"),),
        fields=(FieldSpec(name="title", selector="title", field_type="string", required=True),),
    )


def _probe_run(
    *,
    slug: str = "alpha",
    checked_at: str = NOW,
    status: SourceState = "healthy",
    http_status: int | None = 200,
    latency_ms: int = 12,
    response_bytes: int = 345,
    not_modified: bool = False,
    etag: str | None = '"etag-1"',
    last_modified: str | None = "Wed, 01 Jan 2026 00:00:00 GMT",
    matched_tier: int | None = 1,
    item_count: int = 3,
    field_coverage: Mapping[str, float] | None = None,
    skeleton_hash: str | None = "a" * 64,
    skeleton_paths: tuple[str, ...] = ("title:str",),
    error_message: str | None = None,
) -> ProbeRunInsert:
    return ProbeRunInsert(
        slug=slug,
        checked_at=checked_at,
        status=status,
        http_status=http_status,
        latency_ms=latency_ms,
        response_bytes=response_bytes,
        not_modified=not_modified,
        etag=etag,
        last_modified=last_modified,
        matched_tier=matched_tier,
        item_count=item_count,
        field_coverage={"title": 1.0} if field_coverage is None else field_coverage,
        skeleton_hash=skeleton_hash,
        skeleton_paths=skeleton_paths,
        error_message=error_message,
    )


def _seed_run(
    store: CanaryStore,
    *,
    slug: str = "alpha",
    checked_at: str = NOW,
    status: SourceState = "degraded",
) -> int:
    store.register_source(slug, _profile(), now=NOW)
    return store.insert_probe_run(_probe_run(slug=slug, checked_at=checked_at, status=status))


def _drift_event(
    *,
    run_id: int,
    slug: str = "alpha",
    detected_at: str = NOW,
    severity: Severity = "warning",
    drift_type: DriftType = "cardinality_warning",
    previous_status: SourceState | None = "degraded",
    current_status: SourceState = "degraded",
    previous_skeleton_hash: str | None = "a" * 64,
    current_skeleton_hash: str | None = "a" * 64,
    previous_tier: int | None = 1,
    current_tier: int | None = 1,
    added_paths: tuple[str, ...] = (),
    removed_paths: tuple[str, ...] = (),
    details: str = "cardinality_warning: item_count=1",
) -> DriftEventInsert:
    return DriftEventInsert(
        run_id=run_id,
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


def _table_info(store: CanaryStore, table: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in store.connection.execute(f"PRAGMA table_info({table})")]


def _table_sql(store: CanaryStore, table: str) -> str:
    row = store.connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    assert row is not None
    return "".join(str(row["sql"]).split())


def _foreign_keys(store: CanaryStore, table: str) -> set[tuple[str, str, str, str]]:
    return {
        (str(row["table"]), str(row["from"]), str(row["to"]), str(row["on_delete"]))
        for row in store.connection.execute(f"PRAGMA foreign_key_list({table})")
    }


def _track_connections(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    connections: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    return connections


@pytest.fixture
def store(tmp_path: Path) -> Iterator[CanaryStore]:
    with CanaryStore.open(tmp_path / DB_FILENAME) as opened:
        yield opened


def test_new_database_sets_version_and_creates_tables(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME

    with CanaryStore.open(path) as store:
        assert SCHEMA_VERSION == 1
        version = store.connection.execute("PRAGMA user_version").fetchone()[0]
        assert version == SCHEMA_VERSION
        tables = {
            str(row["name"])
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"sources", "probe_runs", "drift_events"} <= tables


def test_reopening_version_one_database_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    with CanaryStore.open(path) as store:
        store.register_source("alpha", _profile(), now=NOW)
        run_id = store.insert_probe_run(_probe_run())

    with CanaryStore.open(path) as reopened:
        assert reopened.connection.execute("PRAGMA user_version").fetchone()[0] == 1
        source = reopened.get_source("alpha")
        assert source is not None
        assert source.updated_at == NOW
        stored_run = reopened.get_probe_run(run_id)
        assert stored_run is not None
        assert stored_run.field_coverage == {"title": 1.0}


def test_readonly_open_does_not_switch_journal_mode_and_rejects_writes(
    tmp_path: Path,
) -> None:
    path = tmp_path / DB_FILENAME
    with CanaryStore.open(path) as store:
        store.register_source("alpha", _profile(), now=NOW)
        assert store.connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"

    before = path.read_bytes()
    with CanaryStore.open_readonly(path) as readonly:
        assert readonly.connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert readonly.connection.execute("PRAGMA user_version").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            readonly.connection.execute("CREATE TABLE unexpected (value INTEGER)")

    assert path.read_bytes() == before


def test_readonly_open_does_not_initialize_an_empty_database(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()

    with pytest.raises(StorageError, match="no schema"):
        CanaryStore.open_readonly(path)

    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
        tables = raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        assert tables == []
    finally:
        raw.close()


def test_future_version_raises_and_closes_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "future.db"
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("PRAGMA user_version = 2")
    raw.close()
    connections = _track_connections(monkeypatch)

    with pytest.raises(DatabaseVersionError):
        CanaryStore.open(path)

    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_version_one_with_missing_table_raises_schema_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "incomplete.db"
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("CREATE TABLE sources (slug TEXT NOT NULL PRIMARY KEY)")
    raw.execute("PRAGMA user_version = 1")
    raw.close()
    connections = _track_connections(monkeypatch)

    with pytest.raises(DatabaseSchemaError):
        CanaryStore.open(path)

    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")

    raw = sqlite3.connect(path, isolation_level=None)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        raw.close()


def test_sources_schema_exact(store: CanaryStore) -> None:
    assert _table_info(store, "sources") == [
        (0, "slug", "TEXT", 1, None, 1),
        (1, "name", "TEXT", 1, None, 0),
        (2, "url", "TEXT", 1, None, 0),
        (3, "kind", "TEXT", 1, None, 0),
        (4, "enabled", "INTEGER", 1, None, 0),
        (5, "min_items", "INTEGER", 1, None, 0),
        (6, "warn_low_items", "INTEGER", 1, None, 0),
        (7, "max_items", "INTEGER", 1, None, 0),
        (8, "config_hash", "TEXT", 1, None, 0),
        (9, "last_status", "TEXT", 0, None, 0),
        (10, "last_checked_at", "TEXT", 0, None, 0),
        (11, "baseline_run_id", "INTEGER", 0, None, 0),
        (12, "updated_at", "TEXT", 1, None, 0),
    ]
    assert _table_sql(store, "sources") == "".join(_EXPECTED_SOURCES_SQL.split())


def test_probe_runs_schema_exact(store: CanaryStore) -> None:
    assert _table_info(store, "probe_runs") == [
        (0, "run_id", "INTEGER", 1, None, 1),
        (1, "slug", "TEXT", 1, None, 0),
        (2, "checked_at", "TEXT", 1, None, 0),
        (3, "status", "TEXT", 1, None, 0),
        (4, "http_status", "INTEGER", 0, None, 0),
        (5, "latency_ms", "INTEGER", 1, None, 0),
        (6, "response_bytes", "INTEGER", 1, None, 0),
        (7, "not_modified", "INTEGER", 1, "0", 0),
        (8, "etag", "TEXT", 0, None, 0),
        (9, "last_modified", "TEXT", 0, None, 0),
        (10, "matched_tier", "INTEGER", 0, None, 0),
        (11, "item_count", "INTEGER", 1, "0", 0),
        (12, "field_coverage_json", "TEXT", 1, "'{}'", 0),
        (13, "skeleton_hash", "TEXT", 0, None, 0),
        (14, "skeleton_paths_json", "TEXT", 1, "'[]'", 0),
        (15, "error_message", "TEXT", 0, None, 0),
    ]
    assert _table_sql(store, "probe_runs") == "".join(_EXPECTED_PROBE_RUNS_SQL.split())


def test_drift_events_schema_exact(store: CanaryStore) -> None:
    assert _table_info(store, "drift_events") == [
        (0, "event_id", "INTEGER", 1, None, 1),
        (1, "run_id", "INTEGER", 1, None, 0),
        (2, "slug", "TEXT", 1, None, 0),
        (3, "detected_at", "TEXT", 1, None, 0),
        (4, "severity", "TEXT", 1, None, 0),
        (5, "drift_type", "TEXT", 1, None, 0),
        (6, "previous_status", "TEXT", 0, None, 0),
        (7, "current_status", "TEXT", 1, None, 0),
        (8, "previous_skeleton_hash", "TEXT", 0, None, 0),
        (9, "current_skeleton_hash", "TEXT", 0, None, 0),
        (10, "previous_tier", "INTEGER", 0, None, 0),
        (11, "current_tier", "INTEGER", 0, None, 0),
        (12, "added_paths_json", "TEXT", 1, "'[]'", 0),
        (13, "removed_paths_json", "TEXT", 1, "'[]'", 0),
        (14, "details", "TEXT", 1, None, 0),
    ]
    assert _table_sql(store, "drift_events") == "".join(_EXPECTED_DRIFT_EVENTS_SQL.split())


def test_primary_keys_and_foreign_key_actions(store: CanaryStore) -> None:
    assert [(column[1], column[5]) for column in _table_info(store, "sources") if column[5]] == [
        ("slug", 1)
    ]
    assert [(column[1], column[5]) for column in _table_info(store, "probe_runs") if column[5]] == [
        ("run_id", 1)
    ]
    assert [
        (column[1], column[5]) for column in _table_info(store, "drift_events") if column[5]
    ] == [("event_id", 1)]

    assert _foreign_keys(store, "sources") == {
        ("probe_runs", "baseline_run_id", "run_id", "SET NULL"),
    }
    assert _foreign_keys(store, "probe_runs") == {
        ("sources", "slug", "slug", "CASCADE"),
    }
    assert _foreign_keys(store, "drift_events") == {
        ("probe_runs", "run_id", "run_id", "CASCADE"),
        ("sources", "slug", "slug", "CASCADE"),
    }


def _insert_source(store: CanaryStore, **overrides: object) -> None:
    values: dict[str, object] = {
        "slug": "constraint_source",
        "name": "Constraint Source",
        "url": "https://example.com/data.json",
        "kind": "json",
        "enabled": 1,
        "min_items": 1,
        "warn_low_items": 2,
        "max_items": 10,
        "config_hash": "hash",
        "last_status": None,
        "last_checked_at": None,
        "baseline_run_id": None,
        "updated_at": NOW,
    }
    values.update(overrides)
    store.connection.execute(
        """
        INSERT INTO sources (
            slug, name, url, kind, enabled, min_items, warn_low_items, max_items,
            config_hash, last_status, last_checked_at, baseline_run_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(values.values()),
    )


def _insert_probe_run(store: CanaryStore, **overrides: object) -> int:
    values: dict[str, object] = {
        "slug": "constraint_source",
        "checked_at": NOW,
        "status": "healthy",
        "http_status": 200,
        "latency_ms": 10,
        "response_bytes": 100,
        "not_modified": 0,
        "etag": None,
        "last_modified": None,
        "matched_tier": 1,
        "item_count": 3,
        "field_coverage_json": "{}",
        "skeleton_hash": None,
        "skeleton_paths_json": "[]",
        "error_message": None,
    }
    values.update(overrides)
    cursor = store.connection.execute(
        """
        INSERT INTO probe_runs (
            slug, checked_at, status, http_status, latency_ms, response_bytes,
            not_modified, etag, last_modified, matched_tier, item_count,
            field_coverage_json, skeleton_hash, skeleton_paths_json, error_message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(values.values()),
    )
    run_id = cursor.lastrowid
    assert run_id is not None
    return run_id


def _insert_drift_event(store: CanaryStore, *, run_id: int, **overrides: object) -> int:
    values: dict[str, object] = {
        "run_id": run_id,
        "slug": "constraint_source",
        "detected_at": NOW,
        "severity": "info",
        "drift_type": "config_changed",
        "previous_status": None,
        "current_status": "healthy",
        "previous_skeleton_hash": None,
        "current_skeleton_hash": None,
        "previous_tier": None,
        "current_tier": None,
        "added_paths_json": "[]",
        "removed_paths_json": "[]",
        "details": "detail",
    }
    values.update(overrides)
    cursor = store.connection.execute(
        """
        INSERT INTO drift_events (
            run_id, slug, detected_at, severity, drift_type, previous_status,
            current_status, previous_skeleton_hash, current_skeleton_hash,
            previous_tier, current_tier, added_paths_json, removed_paths_json, details
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(values.values()),
    )
    event_id = cursor.lastrowid
    assert event_id is not None
    return event_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "xml"},
        {"enabled": 2},
        {"enabled": -1},
        {"min_items": 0},
        {"warn_low_items": 0},
        {"max_items": 1},
        {"last_status": "unknown"},
    ],
)
def test_sources_check_constraints_reject_invalid_values(
    store: CanaryStore, overrides: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert_source(store, **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "unknown"},
        {"latency_ms": -1},
        {"response_bytes": -1},
        {"not_modified": 2},
        {"matched_tier": 0},
        {"item_count": -1},
    ],
)
def test_probe_runs_check_constraints_reject_invalid_values(
    store: CanaryStore, overrides: dict[str, object]
) -> None:
    _insert_source(store)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_probe_run(store, **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"severity": "fatal"},
        {"drift_type": "bogus"},
        {"current_status": "unknown"},
    ],
)
def test_drift_events_check_constraints_reject_invalid_values(
    store: CanaryStore, overrides: dict[str, object]
) -> None:
    _insert_source(store)
    run_id = _insert_probe_run(store)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_drift_event(store, run_id=run_id, **overrides)


def test_pragmas_foreign_keys_and_wal(store: CanaryStore) -> None:
    foreign_keys = store.connection.execute("PRAGMA foreign_keys").fetchone()[0]
    journal_mode = store.connection.execute("PRAGMA journal_mode").fetchone()[0]

    assert foreign_keys == 1
    assert str(journal_mode).lower() == "wal"


def test_deleting_baseline_run_sets_source_baseline_null(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.update_source_after_run(
        slug="alpha",
        status="healthy",
        checked_at=NOW,
        baseline_run_id=run_id,
        updated_at=NOW,
    )

    store.connection.execute("DELETE FROM probe_runs WHERE run_id = ?", (run_id,))

    source = store.get_source("alpha")
    assert source is not None
    assert source.baseline_run_id is None


def test_deleting_source_cascades_probe_runs_and_drift_events(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    _insert_drift_event(store, run_id=run_id, slug="alpha")

    store.connection.execute("DELETE FROM sources WHERE slug = ?", ("alpha",))

    assert store.get_source("alpha") is None
    assert store.get_probe_run(run_id) is None
    remaining_events = store.connection.execute("SELECT COUNT(*) FROM drift_events").fetchone()[0]
    assert remaining_events == 0


def test_deleting_probe_run_cascades_drift_events(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    _insert_drift_event(store, run_id=run_id, slug="alpha")
    other_run_id = store.insert_probe_run(_probe_run(checked_at=LATER))
    other_event_id = _insert_drift_event(store, run_id=other_run_id, slug="alpha")

    store.connection.execute("DELETE FROM probe_runs WHERE run_id = ?", (run_id,))

    assert store.get_source("alpha") is not None
    events = store.connection.execute("SELECT event_id FROM drift_events").fetchall()
    assert [row[0] for row in events] == [other_event_id]


def test_register_source_inserts_new_source(store: CanaryStore) -> None:
    profile = _profile()

    registration = store.register_source("alpha", profile, now=NOW)

    assert registration.source.slug == "alpha"
    assert registration.source.name == "Example"
    assert registration.source.url == "https://example.com/data.json"
    assert registration.source.kind == "json"
    assert registration.source.enabled is True
    assert registration.source.min_items == 1
    assert registration.source.warn_low_items == 2
    assert registration.source.max_items == 10
    assert registration.source.config_hash == profile.config_hash
    assert registration.source.last_status is None
    assert registration.source.last_checked_at is None
    assert registration.source.baseline_run_id is None
    assert registration.source.updated_at == NOW


def test_same_config_hash_preserves_baseline_and_last_status(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.update_source_after_run(
        slug="alpha",
        status="healthy",
        checked_at=NOW,
        baseline_run_id=run_id,
        updated_at=NOW,
    )

    registration = store.register_source("alpha", _profile(name="Renamed"), now=LATER)

    assert registration.source.name == "Renamed"
    assert registration.source.last_status == "healthy"
    assert registration.source.last_checked_at == NOW
    assert registration.source.baseline_run_id == run_id
    assert registration.source.updated_at == LATER


def test_changed_config_hash_clears_baseline_but_preserves_last_status(
    store: CanaryStore,
) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.update_source_after_run(
        slug="alpha",
        status="healthy",
        checked_at=NOW,
        baseline_run_id=run_id,
        updated_at=NOW,
    )
    changed_profile = _profile(max_items=20)

    registration = store.register_source("alpha", changed_profile, now=LATER)

    assert registration.source.config_hash == changed_profile.config_hash
    assert registration.source.config_hash != _profile().config_hash
    assert registration.source.max_items == 20
    assert registration.source.last_status == "healthy"
    assert registration.source.last_checked_at == NOW
    assert registration.source.baseline_run_id is None
    assert registration.source.updated_at == LATER


def test_get_source_returns_registered_rows(store: CanaryStore) -> None:
    store.register_source("beta", _profile(name="Beta"), now=NOW)
    store.register_source("alpha", _profile(name="Alpha"), now=NOW)

    assert store.get_source("missing") is None
    alpha = store.get_source("alpha")
    beta = store.get_source("beta")
    assert alpha is not None
    assert beta is not None
    assert alpha.slug == "alpha"
    assert alpha.name == "Alpha"
    assert beta.slug == "beta"
    assert beta.name == "Beta"


def test_probe_run_round_trip_serializes_json_and_returns_latest(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    first = _probe_run(
        field_coverage={"zeta": 0.5, "alpha": 1.0},
        skeleton_paths=("zeta:str", "alpha:str"),
        not_modified=True,
    )
    first_id = store.insert_probe_run(first)

    stored = store.get_probe_run(first_id)
    assert stored == ProbeRunRow(
        run_id=first_id,
        slug=first.slug,
        checked_at=first.checked_at,
        status=first.status,
        http_status=first.http_status,
        latency_ms=first.latency_ms,
        response_bytes=first.response_bytes,
        not_modified=True,
        etag=first.etag,
        last_modified=first.last_modified,
        matched_tier=first.matched_tier,
        item_count=first.item_count,
        field_coverage={"alpha": 1.0, "zeta": 0.5},
        skeleton_hash=first.skeleton_hash,
        skeleton_paths=("zeta:str", "alpha:str"),
        error_message=first.error_message,
    )
    raw = store.connection.execute(
        "SELECT field_coverage_json, skeleton_paths_json FROM probe_runs WHERE run_id = ?",
        (first_id,),
    ).fetchone()
    assert raw is not None
    assert raw["field_coverage_json"] == '{"alpha":1.0,"zeta":0.5}'
    assert raw["skeleton_paths_json"] == '["zeta:str","alpha:str"]'

    second_id = store.insert_probe_run(_probe_run(checked_at=LATER, status="changed"))
    latest = store.get_latest_probe_run("alpha")

    assert latest is not None
    assert latest.run_id == second_id
    assert latest.status == "changed"
    assert store.get_latest_probe_run("missing") is None


@pytest.mark.parametrize("coverage", [{"title": -0.01}, {"title": 1.01}])
def test_invalid_coverage_values_raise_value_error(
    store: CanaryStore, coverage: dict[str, float]
) -> None:
    store.register_source("alpha", _profile(), now=NOW)

    with pytest.raises(ValueError, match="field coverage"):
        store.insert_probe_run(_probe_run(field_coverage=coverage))

    count = store.connection.execute("SELECT COUNT(*) FROM probe_runs").fetchone()[0]
    assert count == 0


def test_insert_probe_run_rejects_unknown_slug(store: CanaryStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_probe_run(_probe_run(slug="ghost"))


def test_update_source_after_run_updates_state_and_baseline(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run(status="degraded"))

    store.update_source_after_run(
        slug="alpha",
        status="degraded",
        checked_at=LATER,
        baseline_run_id=run_id,
        updated_at=LATEST,
    )

    source = store.get_source("alpha")
    assert source is not None
    assert source.last_status == "degraded"
    assert source.last_checked_at == LATER
    assert source.baseline_run_id == run_id
    assert source.updated_at == LATEST


def test_update_source_after_run_rejects_cross_source_baseline(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    store.register_source("beta", _profile(), now=NOW)
    beta_run_id = store.insert_probe_run(_probe_run(slug="beta"))

    with pytest.raises(StorageError):
        store.update_source_after_run(
            slug="alpha",
            status="healthy",
            checked_at=NOW,
            baseline_run_id=beta_run_id,
            updated_at=NOW,
        )
    with pytest.raises(StorageError):
        store.update_source_after_run(
            slug="missing",
            status="healthy",
            checked_at=NOW,
            baseline_run_id=None,
            updated_at=NOW,
        )

    alpha = store.get_source("alpha")
    assert alpha is not None
    assert alpha.baseline_run_id is None
    assert alpha.last_status is None


def test_list_probe_runs_for_date_filters_and_orders(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    first = store.insert_probe_run(_probe_run(checked_at="2026-01-02T23:59:59Z"))
    second = store.insert_probe_run(_probe_run(checked_at="2026-01-02T00:00:00Z"))
    third = store.insert_probe_run(_probe_run(checked_at="2026-01-03T00:00:00Z"))

    runs = store.list_probe_runs_for_date("2026-01-02")

    assert [run.run_id for run in runs] == [first, second]
    assert store.list_probe_runs_for_date("2026-01-03")[0].run_id == third
    assert store.list_probe_runs_for_date("2026-01-04") == ()


def test_transaction_commits_on_success_and_rolls_back_on_exception(store: CanaryStore) -> None:
    with store.transaction():
        store.register_source("alpha", _profile(), now=NOW)
        store.insert_probe_run(_probe_run())

    assert store.get_source("alpha") is not None
    assert store.get_latest_probe_run("alpha") is not None

    def run_failing_transaction() -> None:
        with store.transaction():
            store.register_source("beta", _profile(), now=NOW)
            store.insert_probe_run(_probe_run(slug="beta"))
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_failing_transaction()

    assert store.get_source("beta") is None
    assert store.get_latest_probe_run("beta") is None

    registration = store.register_source("gamma", _profile(), now=NOW)
    assert registration.source.slug == "gamma"


def test_corrupt_stored_json_raises_storage_error(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.connection.execute(
        "UPDATE probe_runs SET field_coverage_json = ? WHERE run_id = ?", ("{", run_id)
    )

    with pytest.raises(StorageError):
        store.get_probe_run(run_id)

    store.connection.execute(
        "UPDATE probe_runs SET field_coverage_json = '{}', "
        "skeleton_paths_json = ? WHERE run_id = ?",
        ("not-json", run_id),
    )
    with pytest.raises(StorageError):
        store.get_latest_probe_run("alpha")


def test_corrupt_stored_source_column_type_raises_storage_error(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    store.connection.execute(
        "UPDATE sources SET name = :value WHERE slug = 'alpha'", {"value": b"\x00"}
    )

    with pytest.raises(StorageError):
        store.get_source("alpha")


@pytest.mark.parametrize(
    ("statement", "value"),
    [
        ("UPDATE probe_runs SET latency_ms = :value WHERE run_id = :run_id", "slow"),
        ("UPDATE probe_runs SET http_status = :value WHERE run_id = :run_id", "pending"),
        ("UPDATE probe_runs SET etag = :value WHERE run_id = :run_id", b"\x00"),
    ],
)
def test_corrupt_stored_probe_run_column_type_raises_storage_error(
    store: CanaryStore, statement: str, value: object
) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.connection.execute(statement, {"value": value, "run_id": run_id})

    with pytest.raises(StorageError):
        store.get_probe_run(run_id)


def test_unexpected_stored_enum_value_raises_storage_error(store: CanaryStore) -> None:
    store.register_source("alpha", _profile(), now=NOW)
    run_id = store.insert_probe_run(_probe_run())
    store.connection.execute("PRAGMA ignore_check_constraints = ON")
    store.connection.execute(
        "UPDATE probe_runs SET status = :value WHERE run_id = :run_id",
        {"value": "mystery", "run_id": run_id},
    )

    with pytest.raises(StorageError):
        store.get_probe_run(run_id)


def test_close_is_idempotent_and_blocks_further_use(tmp_path: Path) -> None:
    store = CanaryStore.open(tmp_path / DB_FILENAME)
    store.close()
    store.close()

    with pytest.raises(StorageError):
        store.get_source("alpha")
    with pytest.raises(StorageError), store.transaction():
        pass


def test_first_drift_event_inserts_and_returns_positive_event_id(store: CanaryStore) -> None:
    run_id = _seed_run(store)

    event_id = store.insert_drift_event(_drift_event(run_id=run_id))

    assert event_id is not None
    assert event_id > 0


def test_list_drift_events_returns_all_events_in_event_id_order(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    beta_run = _seed_run(store, slug="beta", checked_at=NOW, status="broken")
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, drift_type="config_changed")
    )
    second_id = store.insert_drift_event(
        _drift_event(run_id=second_run, detected_at=LATER, drift_type="config_changed")
    )
    beta_id = store.insert_drift_event(
        _drift_event(
            run_id=beta_run,
            slug="beta",
            detected_at=NOW,
            drift_type="schema_validation_failed",
            severity="critical",
            current_status="broken",
            details="schema_validation_failed: item_count=0",
        )
    )

    assert first_id is not None
    assert second_id is not None
    assert beta_id is not None
    events = store.list_drift_events()
    assert [event.event_id for event in events] == [first_id, second_id, beta_id]
    assert [event.slug for event in events] == ["alpha", "alpha", "beta"]


def test_list_drift_events_for_date_filters_detected_at_and_orders(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at="2026-01-03T00:00:00Z")
    second_run = _seed_run(store, checked_at="2026-01-02T00:00:00Z")
    third_run = _seed_run(store, checked_at="2026-01-02T00:00:00Z")
    first_id = store.insert_drift_event(
        _drift_event(
            run_id=first_run,
            detected_at="2026-01-02T23:59:59Z",
            drift_type="config_changed",
        )
    )
    second_id = store.insert_drift_event(
        _drift_event(
            run_id=second_run,
            detected_at="2026-01-02T00:00:00Z",
            drift_type="config_changed",
        )
    )
    third_id = store.insert_drift_event(
        _drift_event(
            run_id=third_run,
            detected_at="2026-01-03T00:00:00Z",
            drift_type="config_changed",
        )
    )

    assert first_id is not None
    assert second_id is not None
    assert third_id is not None
    events = store.list_drift_events_for_date("2026-01-02")
    assert [event.event_id for event in events] == [first_id, second_id]
    assert [event.event_id for event in store.list_drift_events_for_date("2026-01-03")] == [
        third_id
    ]
    assert store.list_drift_events_for_date("2026-01-04") == ()


def test_duplicate_signature_with_same_prior_status_is_suppressed(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(_drift_event(run_id=first_run, detected_at=NOW))
    assert first_id is not None

    suppressed = store.insert_drift_event(_drift_event(run_id=second_run, detected_at=LATER))

    assert suppressed is None
    events = store.list_drift_events_for_date("2026-01-02")
    assert [event.event_id for event in events] == [first_id]


def test_different_prior_status_inserts_even_when_latest_signature_matches(
    store: CanaryStore,
) -> None:
    first_run = _seed_run(store, checked_at=NOW, status="degraded")
    _seed_run(store, checked_at=LATER, status="healthy")
    current_run = _seed_run(store, checked_at=LATEST, status="degraded")
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, previous_status=None)
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(run_id=current_run, detected_at=LATEST, previous_status="degraded")
    )

    assert second_id is not None
    assert second_id != first_id


def test_different_details_inserts(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, details="first details")
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(run_id=second_run, detected_at=LATER, details="second details")
    )

    assert second_id is not None
    assert second_id != first_id


def test_different_current_tier_inserts(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, current_tier=2)
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(run_id=second_run, detected_at=LATER, current_tier=3)
    )

    assert second_id is not None
    assert second_id != first_id


def test_different_current_skeleton_hash_inserts(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, current_skeleton_hash="b" * 64)
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(run_id=second_run, detected_at=LATER, current_skeleton_hash="c" * 64)
    )

    assert second_id is not None
    assert second_id != first_id


@pytest.mark.parametrize(
    "case",
    [
        pytest.param((("a",), (), ("b",), ()), id="added"),
        pytest.param(((), ("a",), (), ("b",)), id="removed"),
    ],
)
def test_different_paths_insert(
    store: CanaryStore,
    case: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]],
) -> None:
    first_added, first_removed, second_added, second_removed = case
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(
            run_id=first_run,
            detected_at=NOW,
            added_paths=first_added,
            removed_paths=first_removed,
        )
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(
            run_id=second_run,
            detected_at=LATER,
            added_paths=second_added,
            removed_paths=second_removed,
        )
    )

    assert second_id is not None
    assert second_id != first_id


def test_path_order_is_canonical_for_storage_and_dedupe(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(
            run_id=first_run,
            detected_at=NOW,
            added_paths=("b", "a", "a"),
            removed_paths=("d", "c"),
        )
    )
    assert first_id is not None

    stored = store.list_drift_events_for_date("2026-01-02")[-1]
    assert stored is not None
    assert stored.added_paths == ("a", "b")
    assert stored.removed_paths == ("c", "d")
    raw = store.connection.execute(
        "SELECT added_paths_json, removed_paths_json FROM drift_events WHERE event_id = ?",
        (first_id,),
    ).fetchone()
    assert raw is not None
    assert raw["added_paths_json"] == '["a","b"]'
    assert raw["removed_paths_json"] == '["c","d"]'

    suppressed = store.insert_drift_event(
        _drift_event(
            run_id=second_run,
            detected_at=LATER,
            added_paths=("a", "b"),
            removed_paths=("c", "d"),
        )
    )

    assert suppressed is None


def test_latest_event_of_different_drift_type_does_not_suppress(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW)
    second_run = _seed_run(store, checked_at=LATER)
    first_id = store.insert_drift_event(
        _drift_event(run_id=first_run, detected_at=NOW, drift_type="cardinality_warning")
    )
    assert first_id is not None

    second_id = store.insert_drift_event(
        _drift_event(run_id=second_run, detected_at=LATER, drift_type="tier_fallback")
    )

    assert second_id is not None
    assert second_id != first_id


def test_skeleton_changed_always_inserts_identical_signature(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW, status="changed")
    second_run = _seed_run(store, checked_at=LATER, status="changed")
    event = _drift_event(
        run_id=first_run,
        detected_at=NOW,
        drift_type="skeleton_changed",
        severity="info",
        current_status="changed",
        previous_skeleton_hash="a" * 64,
        current_skeleton_hash="b" * 64,
        added_paths=("title:str",),
        details="skeleton_changed: added_paths=1 removed_paths=0",
    )
    first_id = store.insert_drift_event(event)
    second_id = store.insert_drift_event(replace(event, run_id=second_run, detected_at=LATER))

    assert first_id is not None
    assert second_id is not None
    assert second_id != first_id
    assert len(store.list_drift_events_for_date("2026-01-02")) == 2


def test_config_changed_always_inserts_identical_signature(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW, status="healthy")
    second_run = _seed_run(store, checked_at=LATER, status="healthy")
    event = _drift_event(
        run_id=first_run,
        detected_at=NOW,
        drift_type="config_changed",
        severity="info",
        current_status="healthy",
        details="config_changed: source contract changed; baseline invalidated",
    )
    first_id = store.insert_drift_event(event)
    second_id = store.insert_drift_event(replace(event, run_id=second_run, detected_at=LATER))

    assert first_id is not None
    assert second_id is not None
    assert second_id != first_id
    assert len(store.list_drift_events_for_date("2026-01-02")) == 2


def test_transport_unavailable_deduplicates_under_normal_rule(store: CanaryStore) -> None:
    first_run = _seed_run(store, checked_at=NOW, status="unavailable")
    second_run = _seed_run(store, checked_at=LATER, status="unavailable")
    event = _drift_event(
        run_id=first_run,
        detected_at=NOW,
        drift_type="transport_unavailable",
        severity="critical",
        current_status="unavailable",
        previous_status="healthy",
        current_skeleton_hash=None,
        current_tier=None,
        details="transport_unavailable: connection reset",
    )
    first_id = store.insert_drift_event(event)
    assert first_id is not None

    suppressed = store.insert_drift_event(replace(event, run_id=second_run, detected_at=LATER))

    assert suppressed is None
    assert len(store.list_drift_events_for_date("2026-01-02")) == 1


def test_current_status_mismatch_with_referenced_run_raises(store: CanaryStore) -> None:
    run_id = _seed_run(store, status="healthy")

    with pytest.raises(StorageError):
        store.insert_drift_event(_drift_event(run_id=run_id, current_status="degraded"))

    assert store.list_drift_events() == ()


def test_run_belonging_to_another_slug_raises(store: CanaryStore) -> None:
    _seed_run(store, slug="alpha")
    beta_run = _seed_run(store, slug="beta")

    with pytest.raises(StorageError):
        store.insert_drift_event(_drift_event(run_id=beta_run, slug="alpha"))

    assert store.list_drift_events() == ()
    assert store.list_drift_events() == ()


def test_missing_referenced_run_raises(store: CanaryStore) -> None:
    with pytest.raises(StorageError):
        store.insert_drift_event(_drift_event(run_id=9999))


def test_drift_event_round_trip_includes_parsed_paths(store: CanaryStore) -> None:
    run_id = _seed_run(store, status="broken")

    event_id = store.insert_drift_event(
        DriftEventInsert(
            run_id=run_id,
            slug="alpha",
            detected_at=NOW,
            severity="critical",
            drift_type="schema_validation_failed",
            previous_status="healthy",
            current_status="broken",
            previous_skeleton_hash="a" * 64,
            current_skeleton_hash="b" * 64,
            previous_tier=1,
            current_tier=2,
            added_paths=("zeta:str", "alpha:str"),
            removed_paths=("omega:str", "beta:str"),
            details="schema_validation_failed: item_count=0",
        )
    )

    assert event_id is not None
    assert store.list_drift_events_for_date("2026-01-02")[-1] == DriftEventRow(
        event_id=event_id,
        run_id=run_id,
        slug="alpha",
        detected_at=NOW,
        severity="critical",
        drift_type="schema_validation_failed",
        previous_status="healthy",
        current_status="broken",
        previous_skeleton_hash="a" * 64,
        current_skeleton_hash="b" * 64,
        previous_tier=1,
        current_tier=2,
        added_paths=("alpha:str", "zeta:str"),
        removed_paths=("beta:str", "omega:str"),
        details="schema_validation_failed: item_count=0",
    )


@pytest.mark.parametrize("column", ["added_paths_json", "removed_paths_json"])
def test_corrupt_stored_event_path_json_raises(store: CanaryStore, column: str) -> None:
    run_id = _seed_run(store, checked_at=NOW)
    next_run_id = _seed_run(store, checked_at=LATER)
    event_id = store.insert_drift_event(_drift_event(run_id=run_id))
    assert event_id is not None
    store.connection.execute(
        f"UPDATE drift_events SET {column} = ? WHERE event_id = ?",
        ("not-json", event_id),
    )

    with pytest.raises(StorageError):
        store.list_drift_events_for_date("2026-01-02")
    with pytest.raises(StorageError):
        store.list_drift_events_for_date("2026-01-02")
    with pytest.raises(StorageError):
        store.insert_drift_event(_drift_event(run_id=next_run_id, detected_at=LATER))
    count = store.connection.execute("SELECT COUNT(*) FROM drift_events").fetchone()[0]
    assert count == 1


def test_drift_event_insert_joins_outer_transaction_and_rolls_back(store: CanaryStore) -> None:
    run_id = _seed_run(store, status="healthy")
    event = _drift_event(
        run_id=run_id,
        drift_type="config_changed",
        severity="info",
        previous_status=None,
        current_status="healthy",
        details="config_changed: source contract changed; baseline invalidated",
    )

    def run_failing_transaction() -> None:
        with store.transaction():
            assert store.insert_drift_event(event) is not None
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        run_failing_transaction()

    assert store.list_drift_events_for_date("2026-01-02") == ()
    assert store.list_drift_events() == ()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                "tier_fallback",
                "warning",
                "degraded",
                2,
                "item_count={count}; tier_fallback: matched_tier=2",
            ),
            id="tier-fallback",
        ),
        pytest.param(
            (
                "optional_field_drop",
                "warning",
                "degraded",
                1,
                "item_count={count}; optional_field_drop: notes=0.00 (baseline=1.00)",
            ),
            id="optional-field-drop",
        ),
        pytest.param(
            (
                "schema_validation_failed",
                "critical",
                "broken",
                1,
                "item_count={count}; required field coverage below 1.0: title=0.95",
            ),
            id="schema-validation-failed",
        ),
    ],
)
def test_item_count_fluctuation_does_not_defeat_drift_deduplication(
    store: CanaryStore,
    case: tuple[DriftType, Severity, SourceState, int, str],
) -> None:
    drift_type, severity, current_status, current_tier, details_template = case
    first_run = _seed_run(store, checked_at=NOW, status=current_status)
    second_run = _seed_run(store, checked_at=LATER, status=current_status)

    first_id = store.insert_drift_event(
        _drift_event(
            run_id=first_run,
            detected_at=NOW,
            severity=severity,
            drift_type=drift_type,
            current_status=current_status,
            current_tier=current_tier,
            details=details_template.format(count=20),
        )
    )
    second_id = store.insert_drift_event(
        _drift_event(
            run_id=second_run,
            detected_at=LATER,
            severity=severity,
            drift_type=drift_type,
            current_status=current_status,
            current_tier=current_tier,
            details=details_template.format(count=19),
        )
    )

    assert first_id is not None
    assert second_id is None
    assert len(store.list_drift_events_for_date("2026-01-02")) == 1


def test_cardinality_warning_item_count_change_inserts_a_new_event(
    store: CanaryStore,
) -> None:
    first_run = _seed_run(store, checked_at=NOW, status="degraded")
    second_run = _seed_run(store, checked_at=LATER, status="degraded")

    first_id = store.insert_drift_event(
        _drift_event(
            run_id=first_run,
            detected_at=NOW,
            drift_type="cardinality_warning",
            details="item_count=10; cardinality_warning: item_count=10 within warning band",
        )
    )
    second_id = store.insert_drift_event(
        _drift_event(
            run_id=second_run,
            detected_at=LATER,
            drift_type="cardinality_warning",
            details="item_count=11; cardinality_warning: item_count=11 within warning band",
        )
    )

    assert first_id is not None
    assert second_id is not None
    assert second_id != first_id

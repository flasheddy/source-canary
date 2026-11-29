"""SQLite persistence for sources, probe runs, drift events, and schema versioning."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Literal, Self, cast

from source_canary.evaluator import DriftType, Severity, SourceState
from source_canary.models import SourceProfile

SCHEMA_VERSION = 1

_SOURCE_STATES_SQL = "'healthy', 'changed', 'degraded', 'broken', 'unavailable'"
_SEVERITIES_SQL = "'info', 'warning', 'critical'"
_DRIFT_TYPES_SQL = (
    "'config_changed', 'skeleton_changed', 'tier_fallback', 'cardinality_warning', "
    "'optional_field_drop', 'no_tier_match', 'cardinality_out_of_bounds', "
    "'schema_validation_failed', 'parse_error', 'transport_unavailable'"
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS sources (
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
            last_status IS NULL OR last_status IN ({_SOURCE_STATES_SQL})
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
        status TEXT NOT NULL CHECK (status IN ({_SOURCE_STATES_SQL})),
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
        severity TEXT NOT NULL CHECK (severity IN ({_SEVERITIES_SQL})),
        drift_type TEXT NOT NULL CHECK (drift_type IN ({_DRIFT_TYPES_SQL})),
        previous_status TEXT NULL,
        current_status TEXT NOT NULL CHECK (current_status IN ({_SOURCE_STATES_SQL})),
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

_REQUIRED_TABLES = frozenset({"sources", "probe_runs", "drift_events"})

_SOURCE_COLUMNS = (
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

_PROBE_RUN_COLUMNS = (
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

_DRIFT_EVENT_COLUMNS = (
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

_SELECT_SOURCE = "SELECT " + ", ".join(_SOURCE_COLUMNS) + " FROM sources"
_SELECT_PROBE_RUN = "SELECT " + ", ".join(_PROBE_RUN_COLUMNS) + " FROM probe_runs"
_SELECT_DRIFT_EVENT = "SELECT " + ", ".join(_DRIFT_EVENT_COLUMNS) + " FROM drift_events"


class StorageError(RuntimeError):
    """Raised when the SQLite storage layer cannot fulfil a contract."""


class DatabaseVersionError(StorageError):
    """Raised when ``PRAGMA user_version`` is outside the supported range."""


class DatabaseSchemaError(StorageError):
    """Raised when a version-1 database is missing required tables."""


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
    """The registered source plus whether its contract hash changed."""

    source: SourceRow
    config_changed: bool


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


class CanaryStore:
    """A synchronous SQLite store that enforces the version-1 schema contract."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection: sqlite3.Connection | None = connection
        self._transaction_depth = 0

    @classmethod
    def open(cls, path: Path) -> CanaryStore:
        """Open ``path``, applying the ``PRAGMA user_version`` protocol."""
        try:
            connection = sqlite3.connect(path, isolation_level=None)
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open database {path}: {exc}") from exc
        connection.row_factory = sqlite3.Row
        store = cls(connection)
        try:
            store._initialize()
        except BaseException:
            store.close()
            raise
        return store

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def connection(self) -> sqlite3.Connection:
        """Expose the underlying connection for low-level verification tests."""
        return self._require_connection()

    def close(self) -> None:
        """Close the connection; safe to call more than once."""
        connection = self._connection
        if connection is None:
            return
        self._connection = None
        self._transaction_depth = 0
        try:
            connection.close()
        except sqlite3.Error as exc:
            raise StorageError(f"cannot close database: {exc}") from exc

    @contextmanager
    def transaction(self) -> Generator[None, None, None]:
        """Group writes with ``BEGIN IMMEDIATE``, committing or rolling back."""
        connection = self._require_connection()
        if self._transaction_depth > 0:
            self._transaction_depth += 1
            try:
                yield
            finally:
                self._transaction_depth -= 1
            return

        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StorageError(f"cannot begin transaction: {exc}") from exc
        self._transaction_depth = 1
        try:
            yield
        except BaseException:
            self._transaction_depth = 0
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error as exc:
                raise StorageError(f"cannot roll back transaction: {exc}") from exc
            raise
        else:
            self._transaction_depth = 0
            try:
                connection.execute("COMMIT")
            except sqlite3.Error as exc:
                raise StorageError(f"cannot commit transaction: {exc}") from exc

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------

    def _initialize(self) -> None:
        connection = self._require_connection()
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
            row = connection.execute("PRAGMA user_version").fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"cannot initialize database: {exc}") from exc
        if row is None:
            raise StorageError("cannot read PRAGMA user_version")

        version = int(row[0])
        if version == 0:
            self._create_schema()
            return
        if version == SCHEMA_VERSION:
            self._verify_schema()
            return
        raise DatabaseVersionError(
            f"unsupported database schema version {version}; expected {SCHEMA_VERSION}"
        )

    def _create_schema(self) -> None:
        connection = self._require_connection()
        try:
            with self.transaction():
                for statement in _SCHEMA_STATEMENTS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except sqlite3.Error as exc:
            raise StorageError(f"cannot create database schema: {exc}") from exc

    def _verify_schema(self) -> None:
        connection = self._require_connection()
        try:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"cannot inspect database schema: {exc}") from exc
        present = {str(row["name"]) for row in rows}
        missing = sorted(_REQUIRED_TABLES - present)
        if missing:
            raise DatabaseSchemaError(
                "database schema version 1 is missing required table(s): " + ", ".join(missing)
            )

    # ------------------------------------------------------------------
    # Source registration
    # ------------------------------------------------------------------

    def register_source(self, slug: str, profile: SourceProfile, *, now: str) -> SourceRegistration:
        """Insert or update a source, invalidating the baseline on config change."""
        connection = self._require_connection()
        with self.transaction():
            existing = self.get_source(slug)
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO sources (
                        slug, name, url, kind, enabled, min_items, warn_low_items,
                        max_items, config_hash, last_status, last_checked_at,
                        baseline_run_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                    """,
                    (
                        slug,
                        profile.name,
                        profile.url,
                        profile.kind,
                        int(profile.enabled),
                        profile.min_items,
                        profile.warn_low_items,
                        profile.max_items,
                        profile.config_hash,
                        now,
                    ),
                )
                config_changed = False
            elif existing.config_hash == profile.config_hash:
                connection.execute(
                    """
                    UPDATE sources
                    SET name = ?, url = ?, kind = ?, enabled = ?, min_items = ?,
                        warn_low_items = ?, max_items = ?, config_hash = ?, updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        profile.name,
                        profile.url,
                        profile.kind,
                        int(profile.enabled),
                        profile.min_items,
                        profile.warn_low_items,
                        profile.max_items,
                        profile.config_hash,
                        now,
                        slug,
                    ),
                )
                config_changed = False
            else:
                connection.execute(
                    """
                    UPDATE sources
                    SET name = ?, url = ?, kind = ?, enabled = ?, min_items = ?,
                        warn_low_items = ?, max_items = ?, config_hash = ?,
                        baseline_run_id = NULL, updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        profile.name,
                        profile.url,
                        profile.kind,
                        int(profile.enabled),
                        profile.min_items,
                        profile.warn_low_items,
                        profile.max_items,
                        profile.config_hash,
                        now,
                        slug,
                    ),
                )
                config_changed = True

            registered = self.get_source(slug)
            if registered is None:
                raise StorageError(f"source {slug!r} disappeared during registration")

        return SourceRegistration(source=registered, config_changed=config_changed)

    def get_source(self, slug: str) -> SourceRow | None:
        """Return a source by slug, or ``None`` when it is not registered."""
        connection = self._require_connection()
        row = connection.execute(f"{_SELECT_SOURCE} WHERE slug = ?", (slug,)).fetchone()
        return None if row is None else _source_from_row(row)

    def list_sources(self) -> tuple[SourceRow, ...]:
        """Return every registered source ordered by slug."""
        connection = self._require_connection()
        rows = connection.execute(f"{_SELECT_SOURCE} ORDER BY slug").fetchall()
        return tuple(_source_from_row(row) for row in rows)

    # ------------------------------------------------------------------
    # Probe-run persistence
    # ------------------------------------------------------------------

    def insert_probe_run(self, run: ProbeRunInsert) -> int:
        """Insert one probe run and return its generated ``run_id``."""
        connection = self._require_connection()
        coverage_json = _serialize_field_coverage(run.field_coverage)
        paths_json = _serialize_skeleton_paths(run.skeleton_paths)
        cursor = connection.execute(
            """
            INSERT INTO probe_runs (
                slug, checked_at, status, http_status, latency_ms, response_bytes,
                not_modified, etag, last_modified, matched_tier, item_count,
                field_coverage_json, skeleton_hash, skeleton_paths_json, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.slug,
                run.checked_at,
                run.status,
                run.http_status,
                run.latency_ms,
                run.response_bytes,
                int(run.not_modified),
                run.etag,
                run.last_modified,
                run.matched_tier,
                run.item_count,
                coverage_json,
                run.skeleton_hash,
                paths_json,
                run.error_message,
            ),
        )
        run_id = cursor.lastrowid
        if run_id is None:
            raise StorageError("SQLite did not return a run_id for the inserted probe run")
        return int(run_id)

    def get_probe_run(self, run_id: int) -> ProbeRunRow | None:
        """Return one probe run by primary key, or ``None``."""
        connection = self._require_connection()
        row = connection.execute(f"{_SELECT_PROBE_RUN} WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else _probe_run_from_row(row)

    def get_latest_probe_run(self, slug: str) -> ProbeRunRow | None:
        """Return the highest ``run_id`` for ``slug``, or ``None``."""
        connection = self._require_connection()
        row = connection.execute(
            f"{_SELECT_PROBE_RUN} WHERE slug = ? ORDER BY run_id DESC LIMIT 1", (slug,)
        ).fetchone()
        return None if row is None else _probe_run_from_row(row)

    def list_probe_runs_for_date(self, date: str) -> tuple[ProbeRunRow, ...]:
        """Return every probe run whose ``checked_at`` starts with ``date``."""
        connection = self._require_connection()
        rows = connection.execute(
            f"{_SELECT_PROBE_RUN} WHERE substr(checked_at, 1, 10) = ? ORDER BY run_id",
            (date,),
        ).fetchall()
        return tuple(_probe_run_from_row(row) for row in rows)

    def latest_checked_at(self) -> str | None:
        """Return the ``checked_at`` of the highest ``run_id``, or ``None``."""
        connection = self._require_connection()
        row = connection.execute(
            "SELECT checked_at FROM probe_runs ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        return None if row is None else str(row["checked_at"])

    # ------------------------------------------------------------------
    # Drift-event persistence
    # ------------------------------------------------------------------

    def insert_drift_event(self, event: DriftEventInsert) -> int | None:
        """Insert one drift event after validation and deduplication."""
        connection = self._require_connection()
        added_paths = _canonical_drift_paths(event.added_paths)
        removed_paths = _canonical_drift_paths(event.removed_paths)
        added_paths_json = _serialize_drift_paths(added_paths)
        removed_paths_json = _serialize_drift_paths(removed_paths)
        with self.transaction():
            run_row = connection.execute(
                "SELECT slug, status FROM probe_runs WHERE run_id = ?", (event.run_id,)
            ).fetchone()
            if run_row is None:
                raise StorageError(f"probe run {event.run_id} does not exist")
            if str(run_row["slug"]) != event.slug:
                raise StorageError(
                    f"probe run {event.run_id} belongs to source "
                    f"{run_row['slug']!r}, not {event.slug!r}"
                )
            if str(run_row["status"]) != event.current_status:
                raise StorageError(
                    f"probe run {event.run_id} has status {run_row['status']!r}, "
                    f"not {event.current_status!r}"
                )

            if event.drift_type not in ("skeleton_changed", "config_changed"):
                prior_row = connection.execute(
                    """
                    SELECT status FROM probe_runs
                    WHERE slug = ? AND run_id < ?
                    ORDER BY run_id DESC LIMIT 1
                    """,
                    (event.slug, event.run_id),
                ).fetchone()
                if prior_row is not None and str(prior_row["status"]) == event.current_status:
                    latest_row = connection.execute(
                        f"{_SELECT_DRIFT_EVENT} WHERE slug = ? ORDER BY event_id DESC LIMIT 1",
                        (event.slug,),
                    ).fetchone()
                    if latest_row is not None:
                        latest = _drift_event_from_row(latest_row)
                        if _drift_signature_matches(
                            latest,
                            event,
                            added_paths=added_paths,
                            removed_paths=removed_paths,
                        ):
                            return None

            cursor = connection.execute(
                """
                INSERT INTO drift_events (
                    run_id, slug, detected_at, severity, drift_type, previous_status,
                    current_status, previous_skeleton_hash, current_skeleton_hash,
                    previous_tier, current_tier, added_paths_json, removed_paths_json,
                    details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.run_id,
                    event.slug,
                    event.detected_at,
                    event.severity,
                    event.drift_type,
                    event.previous_status,
                    event.current_status,
                    event.previous_skeleton_hash,
                    event.current_skeleton_hash,
                    event.previous_tier,
                    event.current_tier,
                    added_paths_json,
                    removed_paths_json,
                    event.details,
                ),
            )
            event_id = cursor.lastrowid
            if event_id is None:
                raise StorageError("SQLite did not return an event_id for the inserted drift event")
            return int(event_id)

    def latest_drift_event(self, slug: str) -> DriftEventRow | None:
        """Return the highest ``event_id`` for ``slug``, or ``None``."""
        connection = self._require_connection()
        row = connection.execute(
            f"{_SELECT_DRIFT_EVENT} WHERE slug = ? ORDER BY event_id DESC LIMIT 1",
            (slug,),
        ).fetchone()
        return None if row is None else _drift_event_from_row(row)

    def list_drift_events_for_date(self, date: str) -> tuple[DriftEventRow, ...]:
        """Return every drift event whose ``detected_at`` starts with ``date``."""
        connection = self._require_connection()
        rows = connection.execute(
            f"{_SELECT_DRIFT_EVENT} WHERE substr(detected_at, 1, 10) = ? ORDER BY event_id",
            (date,),
        ).fetchall()
        return tuple(_drift_event_from_row(row) for row in rows)

    def list_drift_events(self) -> tuple[DriftEventRow, ...]:
        """Return every drift event ordered by ``event_id`` ascending."""
        connection = self._require_connection()
        rows = connection.execute(f"{_SELECT_DRIFT_EVENT} ORDER BY event_id ASC").fetchall()
        return tuple(_drift_event_from_row(row) for row in rows)

    # ------------------------------------------------------------------
    # Source state updates
    # ------------------------------------------------------------------

    def update_source_after_run(
        self,
        *,
        slug: str,
        status: SourceState,
        checked_at: str,
        baseline_run_id: int | None,
        updated_at: str,
    ) -> None:
        """Record the latest status and baseline for a registered source."""
        connection = self._require_connection()
        with self.transaction():
            if self.get_source(slug) is None:
                raise StorageError(f"source {slug!r} is not registered")
            if baseline_run_id is not None:
                row = connection.execute(
                    "SELECT slug FROM probe_runs WHERE run_id = ?", (baseline_run_id,)
                ).fetchone()
                if row is None:
                    raise StorageError(f"probe run {baseline_run_id} does not exist")
                if str(row["slug"]) != slug:
                    raise StorageError(
                        f"probe run {baseline_run_id} belongs to source "
                        f"{row['slug']!r}, not {slug!r}"
                    )
            connection.execute(
                """
                UPDATE sources
                SET last_status = ?, last_checked_at = ?, baseline_run_id = ?, updated_at = ?
                WHERE slug = ?
                """,
                (status, checked_at, baseline_run_id, updated_at, slug),
            )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise StorageError("database connection is closed")
        return self._connection


def _source_from_row(row: sqlite3.Row) -> SourceRow:
    return SourceRow(
        slug=str(row["slug"]),
        name=str(row["name"]),
        url=str(row["url"]),
        kind=cast('Literal["html", "json"]', row["kind"]),
        enabled=bool(row["enabled"]),
        min_items=int(row["min_items"]),
        warn_low_items=int(row["warn_low_items"]),
        max_items=int(row["max_items"]),
        config_hash=str(row["config_hash"]),
        last_status=cast("SourceState | None", row["last_status"]),
        last_checked_at=cast("str | None", row["last_checked_at"]),
        baseline_run_id=cast("int | None", row["baseline_run_id"]),
        updated_at=str(row["updated_at"]),
    )


def _probe_run_from_row(row: sqlite3.Row) -> ProbeRunRow:
    return ProbeRunRow(
        run_id=int(row["run_id"]),
        slug=str(row["slug"]),
        checked_at=str(row["checked_at"]),
        status=cast("SourceState", row["status"]),
        http_status=cast("int | None", row["http_status"]),
        latency_ms=int(row["latency_ms"]),
        response_bytes=int(row["response_bytes"]),
        not_modified=bool(row["not_modified"]),
        etag=cast("str | None", row["etag"]),
        last_modified=cast("str | None", row["last_modified"]),
        matched_tier=cast("int | None", row["matched_tier"]),
        item_count=int(row["item_count"]),
        field_coverage=_parse_field_coverage(row["field_coverage_json"]),
        skeleton_hash=cast("str | None", row["skeleton_hash"]),
        skeleton_paths=_parse_skeleton_paths(row["skeleton_paths_json"]),
        error_message=cast("str | None", row["error_message"]),
    )


def _drift_event_from_row(row: sqlite3.Row) -> DriftEventRow:
    return DriftEventRow(
        event_id=int(row["event_id"]),
        run_id=int(row["run_id"]),
        slug=str(row["slug"]),
        detected_at=str(row["detected_at"]),
        severity=cast("Severity", row["severity"]),
        drift_type=cast("DriftType", row["drift_type"]),
        previous_status=cast("SourceState | None", row["previous_status"]),
        current_status=cast("SourceState", row["current_status"]),
        previous_skeleton_hash=cast("str | None", row["previous_skeleton_hash"]),
        current_skeleton_hash=cast("str | None", row["current_skeleton_hash"]),
        previous_tier=cast("int | None", row["previous_tier"]),
        current_tier=cast("int | None", row["current_tier"]),
        added_paths=_parse_drift_paths(row["added_paths_json"], "added_paths_json"),
        removed_paths=_parse_drift_paths(row["removed_paths_json"], "removed_paths_json"),
        details=str(row["details"]),
    )


def _drift_signature_matches(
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
        and _canonical_drift_paths(latest.added_paths) == added_paths
        and _canonical_drift_paths(latest.removed_paths) == removed_paths
        and latest.details == event.details
    )


def _serialize_field_coverage(coverage: Mapping[str, object]) -> str:
    normalized: dict[str, float] = {}
    for name, value in coverage.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"field coverage for {name!r} must be a number within 0.0..1.0")
        number = float(value)
        if not 0.0 <= number <= 1.0:
            raise ValueError(f"field coverage for {name!r} must be within 0.0..1.0; got {number!r}")
        normalized[name] = number
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def _serialize_skeleton_paths(paths: tuple[object, ...]) -> str:
    if any(not isinstance(path, str) for path in paths):
        raise ValueError("skeleton paths must all be strings")
    return json.dumps(list(paths), separators=(",", ":"))


def _parse_field_coverage(raw: object) -> Mapping[str, float]:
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


def _parse_skeleton_paths(raw: object) -> tuple[str, ...]:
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


def _canonical_drift_paths(paths: tuple[object, ...]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for path in paths:
        if not isinstance(path, str):
            raise ValueError("drift event paths must all be strings")
        normalized.add(path)
    return tuple(sorted(normalized))


def _serialize_drift_paths(paths: tuple[str, ...]) -> str:
    return json.dumps(list(paths), separators=(",", ":"))


def _parse_drift_paths(raw: object, column: str) -> tuple[str, ...]:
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


__all__ = [
    "SCHEMA_VERSION",
    "CanaryStore",
    "DatabaseSchemaError",
    "DatabaseVersionError",
    "DriftEventInsert",
    "DriftEventRow",
    "ProbeRunInsert",
    "ProbeRunRow",
    "SourceRegistration",
    "SourceRow",
    "StorageError",
]

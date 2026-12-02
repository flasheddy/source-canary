"""Connection lifecycle, transactions, and queries for the canary store."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Self

from source_canary.db_errors import DatabaseSchemaError, DatabaseVersionError, StorageError
from source_canary.db_rows import (
    DriftEventInsert,
    DriftEventRow,
    ProbeRunInsert,
    ProbeRunRow,
    SourceRegistration,
    SourceRow,
    canonical_drift_paths,
    drift_event_from_row,
    drift_signature_matches,
    probe_run_from_row,
    serialize_drift_paths,
    serialize_field_coverage,
    serialize_skeleton_paths,
    source_from_row,
)
from source_canary.db_schema import (
    REQUIRED_TABLES,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    SELECT_DRIFT_EVENT,
    SELECT_PROBE_RUN,
    SELECT_SOURCE,
)
from source_canary.evaluator import SourceState
from source_canary.models import SourceProfile


class CanaryStore:
    """A synchronous SQLite store that enforces the version-1 schema contract."""

    def __init__(self, connection: sqlite3.Connection, *, read_only: bool = False) -> None:
        self._connection: sqlite3.Connection | None = connection
        self._transaction_depth = 0
        self._read_only = read_only

    @classmethod
    def open(cls, path: Path) -> CanaryStore:
        """Open ``path`` for writes, applying the ``PRAGMA user_version`` protocol."""
        return cls._open(path, read_only=False)

    @classmethod
    def open_readonly(cls, path: Path) -> CanaryStore:
        """Open an existing ``path`` through SQLite's read-only URI mode."""
        return cls._open(path, read_only=True)

    @classmethod
    def _open(cls, path: Path, *, read_only: bool) -> CanaryStore:
        target = f"{path.resolve().as_uri()}?mode=ro" if read_only else path
        try:
            connection = sqlite3.connect(target, uri=read_only, isolation_level=None)
        except sqlite3.Error as exc:
            mode = "read-only " if read_only else ""
            raise StorageError(f"cannot open {mode}database {path}: {exc}") from exc
        connection.row_factory = sqlite3.Row
        store = cls(connection, read_only=read_only)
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
    def transaction(self) -> Generator[None]:
        """Group writes with ``BEGIN IMMEDIATE``, committing or rolling back."""
        if self._read_only:
            raise StorageError("cannot start a transaction on a read-only database")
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
            if not self._read_only:
                connection.execute("PRAGMA journal_mode = WAL").fetchone()
            row = connection.execute("PRAGMA user_version").fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"cannot initialize database: {exc}") from exc
        if row is None:
            raise StorageError("cannot read PRAGMA user_version")

        version = int(row[0])
        if version == 0:
            if self._read_only:
                raise StorageError("database has no schema; read-only open cannot initialize it")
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
                for statement in SCHEMA_STATEMENTS:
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
        missing = sorted(REQUIRED_TABLES - present)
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

            registered = self.get_source(slug)
            if registered is None:
                raise StorageError(f"source {slug!r} disappeared during registration")

        return SourceRegistration(source=registered)

    def get_source(self, slug: str) -> SourceRow | None:
        """Return a source by slug, or ``None`` when it is not registered."""
        connection = self._require_connection()
        row = connection.execute(f"{SELECT_SOURCE} WHERE slug = ?", (slug,)).fetchone()
        return None if row is None else source_from_row(row)

    # ------------------------------------------------------------------
    # Probe-run persistence
    # ------------------------------------------------------------------

    def insert_probe_run(self, run: ProbeRunInsert) -> int:
        """Insert one probe run and return its generated ``run_id``."""
        connection = self._require_connection()
        coverage_json = serialize_field_coverage(run.field_coverage)
        paths_json = serialize_skeleton_paths(run.skeleton_paths)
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
        row = connection.execute(f"{SELECT_PROBE_RUN} WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else probe_run_from_row(row)

    def get_latest_probe_run(self, slug: str) -> ProbeRunRow | None:
        """Return the highest ``run_id`` for ``slug``, or ``None``."""
        connection = self._require_connection()
        row = connection.execute(
            f"{SELECT_PROBE_RUN} WHERE slug = ? ORDER BY run_id DESC LIMIT 1", (slug,)
        ).fetchone()
        return None if row is None else probe_run_from_row(row)

    def list_probe_runs_for_date(self, date: str) -> tuple[ProbeRunRow, ...]:
        """Return every probe run whose ``checked_at`` starts with ``date``."""
        connection = self._require_connection()
        rows = connection.execute(
            f"{SELECT_PROBE_RUN} WHERE substr(checked_at, 1, 10) = ? ORDER BY run_id",
            (date,),
        ).fetchall()
        return tuple(probe_run_from_row(row) for row in rows)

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
        added_paths = canonical_drift_paths(event.added_paths)
        removed_paths = canonical_drift_paths(event.removed_paths)
        added_paths_json = serialize_drift_paths(added_paths)
        removed_paths_json = serialize_drift_paths(removed_paths)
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

            if _is_duplicate_drift_event(
                connection,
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

    def list_drift_events_for_date(self, date: str) -> tuple[DriftEventRow, ...]:
        """Return every drift event whose ``detected_at`` starts with ``date``."""
        connection = self._require_connection()
        rows = connection.execute(
            f"{SELECT_DRIFT_EVENT} WHERE substr(detected_at, 1, 10) = ? ORDER BY event_id",
            (date,),
        ).fetchall()
        return tuple(drift_event_from_row(row) for row in rows)

    def list_drift_events(self) -> tuple[DriftEventRow, ...]:
        """Return every drift event ordered by ``event_id`` ascending."""
        connection = self._require_connection()
        rows = connection.execute(f"{SELECT_DRIFT_EVENT} ORDER BY event_id ASC").fetchall()
        return tuple(drift_event_from_row(row) for row in rows)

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


def _is_duplicate_drift_event(
    connection: sqlite3.Connection,
    event: DriftEventInsert,
    *,
    added_paths: tuple[str, ...],
    removed_paths: tuple[str, ...],
) -> bool:
    if event.drift_type in ("skeleton_changed", "config_changed"):
        return False

    prior_row = connection.execute(
        """
        SELECT status FROM probe_runs
        WHERE slug = ? AND run_id < ?
        ORDER BY run_id DESC LIMIT 1
        """,
        (event.slug, event.run_id),
    ).fetchone()
    if prior_row is None or str(prior_row["status"]) != event.current_status:
        return False

    latest_row = connection.execute(
        f"{SELECT_DRIFT_EVENT} WHERE slug = ? ORDER BY event_id DESC LIMIT 1",
        (event.slug,),
    ).fetchone()
    if latest_row is None:
        return False

    latest = drift_event_from_row(latest_row)
    return drift_signature_matches(
        latest,
        event,
        added_paths=added_paths,
        removed_paths=removed_paths,
    )

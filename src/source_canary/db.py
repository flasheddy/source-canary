"""SQLite persistence for sources, probe runs, drift events, and schema versioning.

This module is the stable import surface for the storage layer.  The
implementation is split by concern: :mod:`source_canary.db_schema` owns the
version-1 DDL and table contract, :mod:`source_canary.db_rows` owns row models
and JSON column codecs, :mod:`source_canary.db_store` owns connection lifecycle
and queries, and :mod:`source_canary.db_errors` owns the exception hierarchy.
"""

from __future__ import annotations

from source_canary.db_errors import DatabaseSchemaError, DatabaseVersionError, StorageError
from source_canary.db_rows import (
    DriftEventInsert,
    DriftEventRow,
    ProbeRunInsert,
    ProbeRunRow,
    SourceRegistration,
    SourceRow,
)
from source_canary.db_schema import SCHEMA_VERSION
from source_canary.db_store import CanaryStore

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

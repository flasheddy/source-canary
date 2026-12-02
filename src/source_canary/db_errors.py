"""Storage-layer exception hierarchy shared by the SQLite modules."""

from __future__ import annotations


class StorageError(RuntimeError):
    """Raised when the SQLite storage layer cannot fulfil a contract."""


class DatabaseVersionError(StorageError):
    """Raised when ``PRAGMA user_version`` is outside the supported range."""


class DatabaseSchemaError(StorageError):
    """Raised when a version-1 database is missing required tables."""

"""Extraction contract observability CLI for public HTML and JSON sources."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

__all__ = ["package_version"]

_DISTRIBUTION_NAME = "source-canary"
_FALLBACK_VERSION = "0.0.0+unknown"


def package_version() -> str:
    """Return the installed distribution version, or a fallback when uninstalled."""
    try:
        return version(_DISTRIBUTION_NAME)
    except PackageNotFoundError:
        return _FALLBACK_VERSION

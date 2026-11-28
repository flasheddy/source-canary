"""Loading and boundary validation for ``sources.toml`` and ``.env``."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from pydantic import ValidationError

from source_canary.models import CanaryConfig, SourceProfile

_FORBIDDEN_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "set-cookie",
    }
)
_HEADER_PLACEHOLDER = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class ConfigError(ValueError):
    """Raised when a configuration file violates the contract."""


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse a minimal gitignored ``.env`` file without expansion."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def load_config(
    path: Path,
    *,
    environ: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> CanaryConfig:
    """Load, merge, expand, and validate a source configuration file."""
    raw = _read_toml(path)
    environment = _build_environment(path, environ, dotenv_path)
    _reject_forbidden_headers(raw)
    _expand_headers(raw, environment)
    try:
        config = CanaryConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(path, exc)) from exc
    _validate_urls_and_allowlist(config)
    return config


def _read_toml(path: Path) -> dict[str, object]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"cannot read configuration file {path}: {exc}") from exc


def _build_environment(
    path: Path,
    environ: Mapping[str, str] | None,
    dotenv_path: Path | None,
) -> dict[str, str]:
    if dotenv_path is None:
        candidate = path.parent / ".env"
        dotenv_path = candidate if candidate.exists() else None

    dotenv_values: dict[str, str] = {}
    if dotenv_path is not None and dotenv_path.exists():
        try:
            dotenv_values = load_dotenv(dotenv_path)
        except FileNotFoundError as exc:
            raise ConfigError(f"dotenv file not found: {dotenv_path}") from exc
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"cannot read dotenv file {dotenv_path}: {exc}") from exc

    process_values = dict(environ) if environ is not None else dict(os.environ)
    return {**dotenv_values, **process_values}


def _reject_forbidden_headers(raw: Mapping[str, object]) -> None:
    sources = raw.get("sources")
    if not isinstance(sources, dict):
        return
    for slug, profile in cast("dict[str, object]", sources).items():
        if not isinstance(profile, dict):
            continue
        headers = cast("dict[str, object]", profile).get("headers")
        if not isinstance(headers, dict):
            continue
        forbidden = [
            name
            for name in cast("dict[str, object]", headers)
            if name.lower() in _FORBIDDEN_HEADERS
        ]
        if forbidden:
            raise ConfigError(
                f"source {slug!r} declares forbidden header(s): {', '.join(sorted(forbidden))}"
            )


def _expand_headers(raw: dict[str, object], environment: Mapping[str, str]) -> None:
    sources = raw.get("sources")
    if not isinstance(sources, dict):
        return
    for profile in cast("dict[str, object]", sources).values():
        if not isinstance(profile, dict):
            continue
        typed_profile = cast("dict[str, object]", profile)
        headers = typed_profile.get("headers")
        if not isinstance(headers, dict):
            continue
        typed_profile["headers"] = {
            key: _expand_header_value(value, environment) if isinstance(value, str) else value
            for key, value in cast("dict[str, object]", headers).items()
        }


def _expand_header_value(value: str, environment: Mapping[str, str]) -> str:
    match = _HEADER_PLACEHOLDER.fullmatch(value)
    if match is None:
        return value
    replacement = environment.get(match.group(1))
    if replacement is None or not replacement.strip():
        return value
    return replacement


def _validate_urls_and_allowlist(config: CanaryConfig) -> None:
    allowed_hosts = {
        _normalize_host(host, context="settings.allowed_hosts", reject_private=False)
        for host in config.settings.allowed_hosts
    }
    for slug, profile in config.sources.items():
        host = _validate_source_url(profile, slug)
        if host not in allowed_hosts:
            raise ConfigError(
                f"source {slug!r} host {host!r} is not present in settings.allowed_hosts"
            )


def _validate_source_url(profile: SourceProfile, slug: str) -> str:
    try:
        parts = urlsplit(profile.url)
    except ValueError as exc:
        raise ConfigError(f"source {slug!r} has an invalid URL") from exc

    if parts.scheme.lower() != "https":
        raise ConfigError(f"source {slug!r} URL must use https://")
    if not parts.netloc:
        raise ConfigError(f"source {slug!r} URL must include a host")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ConfigError(f"source {slug!r} URL must not include embedded credentials")

    try:
        _ = parts.port
    except ValueError as exc:
        raise ConfigError(f"source {slug!r} URL has an invalid port") from exc

    host = parts.hostname
    if not host:
        raise ConfigError(f"source {slug!r} URL must include a host")
    return _normalize_host(host, context=f"source {slug!r}")


def _normalize_host(host: str, *, context: str, reject_private: bool = True) -> str:
    candidate = host.strip().rstrip(".").lower()
    if not candidate:
        raise ConfigError(f"{context} contains an empty hostname")

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        if reject_private and _is_forbidden_address(address):
            raise ConfigError(
                f"{context} must not target a private, loopback, or link-local address"
            )
        return str(address)

    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ConfigError(f"{context} contains an invalid hostname") from exc

    if len(ascii_host) > 253:
        raise ConfigError(f"{context} contains a hostname that is too long")
    if any(_HOST_LABEL.fullmatch(label) is None for label in ascii_host.split(".")):
        raise ConfigError(f"{context} contains an invalid hostname")
    if reject_private and (ascii_host == "localhost" or ascii_host.endswith(".localhost")):
        raise ConfigError(f"{context} must not target localhost")
    return ascii_host


def _is_forbidden_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_forbidden_address(address.ipv4_mapped)
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or address.is_multicast
    )


def _format_validation_error(path: Path, error: ValidationError) -> str:
    details: list[str] = []
    for item in error.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in item["loc"])
        details.append(f"{location}: {item['msg']}" if location else item["msg"])
    return f"invalid configuration in {path}: " + "; ".join(details)


__all__ = [
    "ConfigError",
    "load_config",
    "load_dotenv",
]

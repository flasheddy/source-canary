"""Loading and boundary validation for ``sources.toml`` and ``.env``."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from pydantic import ValidationError
from selectolax.lexbor import LexborHTMLParser, SelectolaxError

from source_canary.boundary import header_placeholder_variable, normalize_host, validate_https_url
from source_canary.models import CanaryConfig

_FORBIDDEN_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "set-cookie",
    }
)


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
    _validate_selectors(config)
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
    variable = header_placeholder_variable(value)
    if variable is None:
        return value
    replacement = environment.get(variable)
    if replacement is None or not replacement.strip():
        return value
    return replacement


def _validate_selectors(config: CanaryConfig) -> None:
    parser = LexborHTMLParser("")
    for slug, profile in config.sources.items():
        if profile.kind != "html":
            continue
        for tier in profile.tiers:
            try:
                parser.css(tier.selector)
            except SelectolaxError as exc:
                raise ConfigError(
                    f"source {slug!r} tier {tier.tier} has an invalid CSS selector"
                ) from exc
        for field in profile.fields:
            try:
                parser.css(field.selector)
            except SelectolaxError as exc:
                raise ConfigError(
                    f"source {slug!r} field {field.name!r} has an invalid CSS selector"
                ) from exc


def _validate_urls_and_allowlist(config: CanaryConfig) -> None:
    try:
        allowed_hosts = {
            normalize_host(host, context="settings.allowed_hosts", reject_private=False)
            for host in config.settings.allowed_hosts
        }
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    for slug, profile in config.sources.items():
        try:
            host = validate_https_url(profile.url, context=f"source {slug!r}")
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        if host not in allowed_hosts:
            raise ConfigError(
                f"source {slug!r} host {host!r} is not present in settings.allowed_hosts"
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

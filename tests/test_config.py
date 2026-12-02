"""Tests for exit codes, configuration models, and ``sources.toml`` loading."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import pytest
from pydantic import BaseModel

from source_canary import exit_codes
from source_canary.config import ConfigError, load_config, load_dotenv
from source_canary.exit_codes import (
    EXIT_CONTRACT_ERROR,
    EXIT_DEGRADED,
    EXIT_EX_USAGE,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
    resolve_batch_exit,
)
from source_canary.models import (
    CanaryConfig,
    FieldSpec,
    Settings,
    SourceProfile,
    TierSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SOURCES = REPO_ROOT / "sources.toml"

_FIELD_BLOCK = """[[sources.example.fields]]
name = "title"
selector = "title"
field_type = "string"
required = true"""


def _empty_dotenv(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_text("", encoding="utf-8")
    return path


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "sources.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


def _field_block(
    *,
    name: str = "title",
    selector: str = "title",
    attr: str | None = None,
    field_type: str = "string",
    pattern: str | None = None,
    required: bool = True,
) -> str:
    lines = [
        "[[sources.example.fields]]",
        f'name = "{name}"',
        f'selector = "{selector}"',
    ]
    if attr is not None:
        lines.append(f'attr = "{attr}"')
    lines.append(f'field_type = "{field_type}"')
    if pattern is not None:
        escaped_pattern = pattern.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'pattern = "{escaped_pattern}"')
    lines.append(f"required = {str(required).lower()}")
    return "\n".join(lines)


def _config_text(
    *,
    preamble: str = "",
    user_agent: str = "source-canary-test/0.1.0",
    timeout_seconds: float | None = 15.0,
    min_interval_seconds: float | None = 1.0,
    max_response_bytes: int | None = 5_242_880,
    settings_extra: str = "",
    allowed_hosts: tuple[str, ...] = ("www.federalregister.gov",),
    url: str = "https://www.federalregister.gov/api/v1/documents.json",
    kind: str = "json",
    enabled: bool | None = True,
    items_mode: str = "",
    min_items: int = 1,
    warn_low_items: int = 1,
    max_items: int = 10,
    headers: str = "",
    tiers: tuple[int, ...] = (1,),
    tiers_block: str | None = None,
    fields: str = _FIELD_BLOCK,
    source_extra: str = "",
) -> str:
    settings_lines = ["[settings]", f'user_agent = "{user_agent}"']
    if timeout_seconds is not None:
        settings_lines.append(f"timeout_seconds = {timeout_seconds}")
    if min_interval_seconds is not None:
        settings_lines.append(f"min_interval_seconds = {min_interval_seconds}")
    if max_response_bytes is not None:
        settings_lines.append(f"max_response_bytes = {max_response_bytes}")
    if settings_extra:
        settings_lines.append(settings_extra)
    host_lines = [f'    "{host}",' for host in allowed_hosts]
    settings_lines.append("allowed_hosts = [\n" + "\n".join(host_lines) + "\n]")

    source_lines = [
        "[sources.example]",
        'name = "Example Source"',
        f'url = "{url}"',
        f'kind = "{kind}"',
    ]
    if enabled is not None:
        source_lines.append(f"enabled = {str(enabled).lower()}")
    if items_mode:
        source_lines.append(f'items_mode = "{items_mode}"')
    source_lines.extend(
        [
            f"min_items = {min_items}",
            f"warn_low_items = {warn_low_items}",
            f"max_items = {max_items}",
        ]
    )
    if headers:
        source_lines.append(f"headers = {headers}")
    if source_extra:
        source_lines.append(source_extra)

    if tiers_block is None:
        tiers_block = "\n\n".join(
            "\n".join(
                [
                    "[[sources.example.tiers]]",
                    f"tier = {tier}",
                    f'selector = "tier_{tier}"',
                    f'description = "tier {tier}"',
                ]
            )
            for tier in tiers
        )

    sections = ["\n".join(settings_lines), "\n".join(source_lines), tiers_block, fields]
    return preamble + "\n\n".join(sections) + "\n"


def _tier(tier: int = 1, selector: str = "results") -> TierSpec:
    return TierSpec(tier=tier, selector=selector, description=f"tier {tier}")


type _FieldType = Literal["string", "int", "float", "bool", "url", "iso_date", "regex"]


def _field(
    *,
    name: str = "title",
    selector: str = "title",
    attr: str | None = None,
    field_type: _FieldType = "string",
    pattern: str | None = None,
    required: bool = True,
) -> FieldSpec:
    return FieldSpec(
        name=name,
        selector=selector,
        attr=attr,
        field_type=field_type,
        pattern=pattern,
        required=required,
    )


def _profile(**overrides: object) -> SourceProfile:
    payload: dict[str, object] = {
        "name": "Example Source",
        "url": "https://www.federalregister.gov/api/v1/documents.json",
        "kind": "json",
        "min_items": 1,
        "warn_low_items": 2,
        "max_items": 10,
        "tiers": (_tier(),),
        "fields": (_field(),),
    }
    payload.update(overrides)
    return SourceProfile.model_validate(payload)


# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------


def test_exit_code_constants_and_exports() -> None:
    assert EXIT_SUCCESS == 0
    assert EXIT_CONTRACT_ERROR == 1
    assert EXIT_DEGRADED == 3
    assert EXIT_EX_USAGE == 64
    assert EXIT_UNAVAILABLE == 69
    assert not hasattr(exit_codes, "EXIT_SCHEMA_ERROR")
    assert not hasattr(exit_codes, "EXIT_EMPTY_BATCH")
    assert set(exit_codes.__all__) == {
        "EXIT_CONTRACT_ERROR",
        "EXIT_DEGRADED",
        "EXIT_EX_USAGE",
        "EXIT_SUCCESS",
        "EXIT_UNAVAILABLE",
        "resolve_batch_exit",
    }


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        pytest.param((), EXIT_SUCCESS, id="empty"),
        pytest.param([EXIT_SUCCESS], EXIT_SUCCESS, id="success"),
        pytest.param([EXIT_DEGRADED], EXIT_DEGRADED, id="degraded"),
        pytest.param([EXIT_DEGRADED, EXIT_UNAVAILABLE], EXIT_UNAVAILABLE, id="unavailable"),
        pytest.param([EXIT_UNAVAILABLE, EXIT_CONTRACT_ERROR], EXIT_CONTRACT_ERROR, id="broken"),
        pytest.param([EXIT_CONTRACT_ERROR, EXIT_EX_USAGE], EXIT_EX_USAGE, id="usage"),
        pytest.param([EXIT_DEGRADED, EXIT_SUCCESS], EXIT_DEGRADED, id="degraded-over-success"),
        pytest.param(
            [EXIT_SUCCESS, EXIT_DEGRADED, EXIT_UNAVAILABLE, EXIT_CONTRACT_ERROR, EXIT_EX_USAGE],
            EXIT_EX_USAGE,
            id="full-precedence",
        ),
        pytest.param(iter([EXIT_SUCCESS, EXIT_DEGRADED]), EXIT_DEGRADED, id="iterator"),
    ],
)
def test_resolve_batch_exit(codes: Iterable[int], expected: int) -> None:
    assert resolve_batch_exit(codes) == expected


@pytest.mark.parametrize("code", [2, 4, 5, 42, 65, 70, 100, -1])
def test_resolve_batch_exit_rejects_unknown_codes(code: int) -> None:
    with pytest.raises(ValueError, match="unknown exit code"):
        resolve_batch_exit([EXIT_SUCCESS, code])


# ---------------------------------------------------------------------------
# Locked repository configuration
# ---------------------------------------------------------------------------


def test_repo_sources_toml_matches_locked_profiles(tmp_path: Path) -> None:
    config = load_config(REPO_SOURCES, environ={}, dotenv_path=_empty_dotenv(tmp_path))

    assert set(config.sources) == {
        "fedreg_documents",
        "sec_edgar_submissions",
        "datagov_datasets",
    }
    assert config.settings.user_agent == (
        "source-canary/0.1.0 (+https://github.com/example/source-canary)"
    )
    assert config.settings.timeout_seconds == 15.0
    assert config.settings.min_interval_seconds == 1.0
    assert config.settings.max_response_bytes == 5_242_880
    assert config.settings.allowed_hosts == (
        "www.federalregister.gov",
        "data.sec.gov",
        "catalog.data.gov",
    )

    fedreg = config.sources["fedreg_documents"]
    assert fedreg.name == "Federal Register Documents API"
    assert fedreg.url == ("https://www.federalregister.gov/api/v1/documents.json?per_page=20")
    assert fedreg.kind == "json"
    assert fedreg.enabled is True
    assert fedreg.items_mode == "objects"
    assert (fedreg.min_items, fedreg.warn_low_items, fedreg.max_items) == (5, 15, 50)
    assert [tier.tier for tier in fedreg.tiers] == [1]
    assert [tier.selector for tier in fedreg.tiers] == ["results"]
    assert [field.name for field in fedreg.fields] == [
        "document_number",
        "title",
        "type",
        "publication_date",
        "html_url",
        "abstract",
    ]
    assert fedreg.headers == {}

    sec = config.sources["sec_edgar_submissions"]
    assert sec.name == "SEC EDGAR Company Submissions (Apple Inc.)"
    assert sec.url == "https://data.sec.gov/submissions/CIK0000320193.json"
    assert sec.kind == "json"
    assert sec.enabled is True
    assert sec.items_mode == "columnar"
    assert (sec.min_items, sec.warn_low_items, sec.max_items) == (50, 50, 2000)
    assert [tier.tier for tier in sec.tiers] == [1]
    assert [tier.selector for tier in sec.tiers] == ["filings.recent"]
    assert [field.name for field in sec.fields] == [
        "accessionNumber",
        "filingDate",
        "form",
        "primaryDocument",
        "reportDate",
    ]
    assert sec.headers == {"User-Agent": "${SEC_USER_AGENT}"}

    datagov = config.sources["datagov_datasets"]
    assert datagov.name == "Data.gov Catalog Dataset Listing"
    assert datagov.url == "https://catalog.data.gov/"
    assert datagov.kind == "html"
    assert datagov.enabled is True
    assert datagov.items_mode == "objects"
    assert (datagov.min_items, datagov.warn_low_items, datagov.max_items) == (5, 15, 50)
    assert [tier.tier for tier in datagov.tiers] == [1, 2]
    assert [tier.selector for tier in datagov.tiers] == [
        "li.organization-datasets__item",
        "div.dataset-content",
    ]
    assert [field.name for field in datagov.fields] == [
        "title",
        "dataset_url",
        "organization",
        "notes",
    ]
    assert datagov.fields[0].attr == "text"
    assert datagov.fields[1].attr == "href"
    assert datagov.headers == {}


# ---------------------------------------------------------------------------
# config_hash
# ---------------------------------------------------------------------------


def test_config_hash_excludes_name_enabled_and_headers() -> None:
    base = _profile()
    changed = _profile(
        name="Renamed Source",
        enabled=False,
        headers={"User-Agent": "test-agent/1.0", "X-Trace": "abc"},
    )
    assert base.config_hash == changed.config_hash
    assert len(base.config_hash) == 64
    assert set(base.config_hash) <= set("0123456789abcdef")


def test_config_hash_is_stable_across_construction_key_order() -> None:
    base = _profile()
    payload: dict[str, object] = {
        "name": base.name,
        "url": base.url,
        "kind": base.kind,
        "enabled": base.enabled,
        "items_mode": base.items_mode,
        "min_items": base.min_items,
        "warn_low_items": base.warn_low_items,
        "max_items": base.max_items,
        "headers": base.headers,
        "tiers": base.tiers,
        "fields": base.fields,
    }
    reordered = SourceProfile.model_validate(dict(reversed(list(payload.items()))))
    assert reordered.config_hash == base.config_hash


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(_profile(url="https://www.federalregister.gov/other.json"), id="url"),
        pytest.param(_profile(kind="html"), id="kind"),
        pytest.param(_profile(items_mode="columnar"), id="items-mode"),
        pytest.param(_profile(min_items=2), id="min-items"),
        pytest.param(_profile(warn_low_items=3), id="warn-low-items"),
        pytest.param(_profile(max_items=9), id="max-items"),
        pytest.param(_profile(tiers=(_tier(selector="results_v2"),)), id="tier-selector"),
        pytest.param(
            _profile(tiers=(_tier(), _tier(tier=2, selector="fallback"))),
            id="additional-tier",
        ),
        pytest.param(_profile(fields=(_field(selector="headline"),)), id="field-selector"),
        pytest.param(_profile(fields=(_field(name="headline"),)), id="field-name"),
        pytest.param(_profile(fields=(_field(field_type="int"),)), id="field-type"),
        pytest.param(_profile(fields=(_field(required=False),)), id="field-required"),
        pytest.param(_profile(fields=(_field(pattern="^x$"),)), id="field-pattern"),
        pytest.param(_profile(fields=(_field(attr="value"),)), id="field-attr"),
        pytest.param(
            _profile(fields=(_field(), _field(name="extra", selector="extra"))),
            id="additional-field",
        ),
    ],
)
def test_config_hash_changes_for_contract_changes(changed: SourceProfile) -> None:
    assert changed.config_hash != _profile().config_hash


# ---------------------------------------------------------------------------
# Config loading failures
# ---------------------------------------------------------------------------


def test_config_error_is_value_error() -> None:
    assert issubclass(ConfigError, ValueError)


@pytest.mark.parametrize("model", [Settings, TierSpec, FieldSpec, SourceProfile, CanaryConfig])
def test_models_use_strict_frozen_config(model: type[BaseModel]) -> None:
    assert model.model_config.get("extra") == "forbid"
    assert model.model_config.get("frozen") is True
    assert model.model_config.get("str_strip_whitespace") is True


def test_malformed_toml_raises_config_error(tmp_path: Path) -> None:
    path = _write_config(tmp_path, "[settings\n")
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_missing_config_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(
            tmp_path / "does-not-exist.toml",
            environ={},
            dotenv_path=_empty_dotenv(tmp_path),
        )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_config_text(preamble='bogus = "x"\n'), id="top-level"),
        pytest.param(_config_text(settings_extra='bogus = "x"'), id="settings"),
        pytest.param(_config_text(source_extra='bogus = "x"'), id="source"),
        pytest.param(
            _config_text(
                tiers_block=(
                    "[[sources.example.tiers]]\n"
                    'tier = 1\nselector = "results"\ndescription = "primary"\n'
                    'bogus = "x"'
                )
            ),
            id="tier",
        ),
        pytest.param(_config_text(fields=_field_block() + '\nbogus = "x"'), id="field"),
    ],
)
def test_unknown_keys_raise_config_error(tmp_path: Path, text: str) -> None:
    path = _write_config(tmp_path, text)
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize("timeout_seconds", [0.0, -1.0])
def test_timeout_seconds_must_be_positive(tmp_path: Path, timeout_seconds: float) -> None:
    path = _write_config(tmp_path, _config_text(timeout_seconds=timeout_seconds))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize("min_interval_seconds", [-0.1, -1.0])
def test_min_interval_seconds_must_be_non_negative(
    tmp_path: Path, min_interval_seconds: float
) -> None:
    path = _write_config(tmp_path, _config_text(min_interval_seconds=min_interval_seconds))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize("max_response_bytes", [1023, 10_485_761])
def test_max_response_bytes_must_be_within_bounds(tmp_path: Path, max_response_bytes: int) -> None:
    path = _write_config(tmp_path, _config_text(max_response_bytes=max_response_bytes))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_unknown_kind_raises_config_error(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _config_text(kind="xml"))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_unknown_items_mode_raises_config_error(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _config_text(items_mode="rows"))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_unknown_field_type_raises_config_error(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _config_text(fields=_field_block(field_type="date")))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "Authorization",
        "authorization",
        "AUTHORIZATION",
        "Cookie",
        "cookie",
        "Proxy-Authorization",
        "proxy-authorization",
        "Set-Cookie",
        "set-cookie",
    ],
)
def test_forbidden_headers_are_rejected_case_insensitively(tmp_path: Path, header: str) -> None:
    path = _write_config(
        tmp_path,
        _config_text(headers=f'{{ {header} = "do-not-print-me" }}'),
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert "do-not-print-me" not in str(excinfo.value)


def test_model_validation_errors_do_not_leak_header_values(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(
            headers='{ X-Private = "do-not-print-me" }',
            tiers=(1, 3),
        ),
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert "do-not-print-me" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# URL and host allowlist boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://www.federalregister.gov/api/v1/documents.json", id="http"),
        pytest.param(
            "https://user:pass@www.federalregister.gov/api/v1/documents.json",
            id="credentials",
        ),
        pytest.param("https://localhost/", id="localhost"),
        pytest.param("https://127.0.0.1/", id="ipv4-loopback"),
        pytest.param("https://10.0.0.1/", id="ipv4-rfc1918-10"),
        pytest.param("https://172.16.0.1/", id="ipv4-rfc1918-172"),
        pytest.param("https://192.168.1.1/", id="ipv4-rfc1918-192"),
        pytest.param("https://169.254.1.1/", id="ipv4-link-local"),
        pytest.param("https://[::1]/", id="ipv6-loopback"),
        pytest.param("https://[fe80::1]/", id="ipv6-link-local"),
        pytest.param("https://[fc00::1]/", id="ipv6-ula-fc"),
        pytest.param("https://[fd12:3456::1]/", id="ipv6-ula-fd"),
    ],
)
def test_invalid_source_urls_are_rejected(tmp_path: Path, url: str) -> None:
    path = _write_config(
        tmp_path,
        _config_text(url=url, allowed_hosts=(_host_of(url),)),
    )
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_source_host_must_be_in_allowlist(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(allowed_hosts=("data.sec.gov",)),
    )
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_allowlist_matching_is_case_insensitive(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(
            url="https://WWW.FEDERALREGISTER.GOV/api/v1/documents.json",
            allowed_hosts=("WWW.FEDERALREGISTER.GOV",),
        ),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.sources["example"].url == (
        "https://WWW.FEDERALREGISTER.GOV/api/v1/documents.json"
    )


def test_allowlist_matching_is_idna_normalized(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(
            url="https://bücher.example/items",
            allowed_hosts=("XN--BCHER-KVA.EXAMPLE",),
        ),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.sources["example"].url == "https://bücher.example/items"


# ---------------------------------------------------------------------------
# Tier, cardinality, and field invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tiers",
    [
        pytest.param((1, 3), id="gap"),
        pytest.param((2,), id="does-not-start-at-one"),
        pytest.param((1, 1), id="duplicate"),
        pytest.param((1, 2, 2), id="duplicate-later"),
        pytest.param((1, 2, 4), id="gap-later"),
        pytest.param((0,), id="zero"),
        pytest.param((-1,), id="negative"),
    ],
)
def test_tier_numbers_must_be_contiguous(tmp_path: Path, tiers: tuple[int, ...]) -> None:
    path = _write_config(tmp_path, _config_text(tiers=tiers))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize(
    "bounds",
    [
        pytest.param((0, 0, 10), id="min-below-one"),
        pytest.param((-1, 0, 10), id="min-negative"),
        pytest.param((1, 0, 10), id="warn-below-min"),
        pytest.param((1, 5, 4), id="max-below-warn"),
        pytest.param((5, 4, 10), id="warn-below-min-larger"),
    ],
)
def test_cardinality_bounds_must_be_ordered(tmp_path: Path, bounds: tuple[int, int, int]) -> None:
    min_items, warn_low_items, max_items = bounds
    path = _write_config(
        tmp_path,
        _config_text(
            min_items=min_items,
            warn_low_items=warn_low_items,
            max_items=max_items,
        ),
    )
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("1title", id="leading-digit"),
        pytest.param("field-name", id="hyphen"),
        pytest.param("field name", id="space"),
        pytest.param("", id="empty"),
        pytest.param("ünicode", id="non-ascii"),
    ],
)
def test_field_names_must_be_identifiers(tmp_path: Path, name: str) -> None:
    path = _write_config(tmp_path, _config_text(fields=_field_block(name=name)))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_duplicate_field_names_are_rejected(tmp_path: Path) -> None:
    fields = "\n\n".join(
        [
            _field_block(name="title", selector="title"),
            _field_block(name="title", selector="headline"),
        ]
    )
    path = _write_config(tmp_path, _config_text(fields=fields))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_regex_field_type_requires_pattern(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _config_text(fields=_field_block(field_type="regex")))
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize(
    ("field_type", "pattern"),
    [
        pytest.param("regex", "[", id="regex-field"),
        pytest.param("string", "[", id="string-field"),
        pytest.param("url", "(", id="url-field"),
    ],
)
def test_supplied_patterns_must_compile(tmp_path: Path, field_type: str, pattern: str) -> None:
    path = _write_config(
        tmp_path,
        _config_text(fields=_field_block(field_type=field_type, pattern=pattern)),
    )
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


def test_valid_regex_field_loads(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(fields=_field_block(field_type="regex", pattern=r"^[A-Z]{2}-\d+$")),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.sources["example"].fields[0].pattern == r"^[A-Z]{2}-\d+$"


def test_json_attr_must_be_none_or_value(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(fields=_field_block(attr="href")),
    )
    with pytest.raises(ConfigError):
        load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))


@pytest.mark.parametrize("attr", [None, "value"])
def test_json_attr_value_is_allowed(tmp_path: Path, attr: str | None) -> None:
    path = _write_config(
        tmp_path,
        _config_text(fields=_field_block(attr=attr)),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.sources["example"].fields[0].attr == attr


@pytest.mark.parametrize("attr", [None, "text", "href"])
def test_html_attrs_are_allowed(tmp_path: Path, attr: str | None) -> None:
    path = _write_config(
        tmp_path,
        _config_text(kind="html", fields=_field_block(attr=attr)),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.sources["example"].fields[0].attr == attr


# ---------------------------------------------------------------------------
# .env handling
# ---------------------------------------------------------------------------


def test_load_dotenv_parses_minimal_file(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "\n".join(
            [
                "# comment line",
                "",
                "   ",
                'SEC_USER_AGENT="Agent From File"',
                "SINGLE='single value'",
                "EQUALS=a=b=c",
                "SPACED =  padded  ",
                "EXPANDED=${SEC_USER_AGENT}",
                "NO_EQUALS_LINE",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert load_dotenv(path) == {
        "SEC_USER_AGENT": "Agent From File",
        "SINGLE": "single value",
        "EQUALS": "a=b=c",
        "SPACED": "padded",
        "EXPANDED": "${SEC_USER_AGENT}",
    }


def test_header_expands_from_dotenv(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text('SEC_USER_AGENT="Agent From File"\n', encoding="utf-8")
    path = _write_config(
        tmp_path,
        _config_text(headers='{ User-Agent = "${SEC_USER_AGENT}" }'),
    )
    config = load_config(path, environ={}, dotenv_path=dotenv)
    assert config.sources["example"].headers["User-Agent"] == "Agent From File"


def test_process_environment_overrides_dotenv(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text('SEC_USER_AGENT="from-dotenv"\n', encoding="utf-8")
    path = _write_config(
        tmp_path,
        _config_text(headers='{ User-Agent = "${SEC_USER_AGENT}" }'),
    )
    config = load_config(
        path,
        environ={"SEC_USER_AGENT": "from-process"},
        dotenv_path=dotenv,
    )
    assert config.sources["example"].headers["User-Agent"] == "from-process"


def test_missing_explicit_dotenv_is_ignored(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(headers='{ User-Agent = "${SEC_USER_AGENT}" }'),
    )
    config = load_config(
        path,
        environ={},
        dotenv_path=tmp_path / "absent.env",
    )
    assert config.sources["example"].headers["User-Agent"] == "${SEC_USER_AGENT}"


@pytest.mark.parametrize(
    ("dotenv_text", "environ"),
    [
        pytest.param("", {}, id="missing"),
        pytest.param("SEC_USER_AGENT=\n", {}, id="empty-file"),
        pytest.param('SEC_USER_AGENT=""\n', {}, id="quoted-empty-file"),
        pytest.param('SEC_USER_AGENT="   "\n', {}, id="whitespace-file"),
        pytest.param(
            'SEC_USER_AGENT="from-file"\n',
            {"SEC_USER_AGENT": ""},
            id="empty-process",
        ),
        pytest.param("", {"SEC_USER_AGENT": "   "}, id="whitespace-process"),
    ],
)
def test_missing_or_empty_environment_keeps_literal_placeholder(
    tmp_path: Path, dotenv_text: str, environ: dict[str, str]
) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(dotenv_text, encoding="utf-8")
    path = _write_config(
        tmp_path,
        _config_text(headers='{ User-Agent = "${SEC_USER_AGENT}" }'),
    )
    config = load_config(path, environ=environ, dotenv_path=dotenv)
    assert config.sources["example"].headers["User-Agent"] == "${SEC_USER_AGENT}"


@pytest.mark.parametrize(
    "value",
    [
        "Bearer ${SEC_USER_AGENT}",
        "${SEC_USER_AGENT} extra",
        "${SEC_USER_AGENT:-fallback}",
    ],
)
def test_header_expansion_requires_an_exact_placeholder(tmp_path: Path, value: str) -> None:
    path = _write_config(
        tmp_path,
        _config_text(headers=f'{{ User-Agent = "{value}" }}'),
    )
    config = load_config(
        path,
        environ={"SEC_USER_AGENT": "agent"},
        dotenv_path=_empty_dotenv(tmp_path),
    )
    assert config.sources["example"].headers["User-Agent"] == value


# ---------------------------------------------------------------------------
# Model defaults
# ---------------------------------------------------------------------------


def test_model_defaults(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        _config_text(
            enabled=None,
            items_mode="",
            timeout_seconds=None,
            min_interval_seconds=None,
            max_response_bytes=None,
        ),
    )
    config = load_config(path, environ={}, dotenv_path=_empty_dotenv(tmp_path))
    assert config.settings.timeout_seconds == 15.0
    assert config.settings.min_interval_seconds == 1.0
    assert config.settings.max_response_bytes == 5_242_880
    source = config.sources["example"]
    assert source.enabled is True
    assert source.items_mode == "objects"
    assert source.headers == {}

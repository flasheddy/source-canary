"""Tests for hostname and URL boundary validation."""

from __future__ import annotations

import pytest

from source_canary.boundary import normalize_host, validate_https_url


@pytest.mark.parametrize(
    "host",
    ["intranet", "metadata", "example", "foo.local", "foo.internal", "service.home.arpa"],
)
def test_normalize_host_rejects_single_label_and_private_suffix_hosts(host: str) -> None:
    with pytest.raises(ValueError, match="hostname"):
        normalize_host(host, context="test host")


@pytest.mark.parametrize(
    "url",
    [
        "https://intranet/",
        "https://metadata/",
        "https://example/",
        "https://foo.local/",
        "https://foo.internal/",
        "https://service.home.arpa/",
    ],
)
def test_validate_https_url_rejects_single_label_and_private_suffix_urls(url: str) -> None:
    with pytest.raises(ValueError, match="hostname"):
        validate_https_url(url, context="test url")


def test_validate_https_url_rejects_zero_port() -> None:
    with pytest.raises(ValueError, match="port"):
        validate_https_url("https://example.com:0", context="test url")


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("example.com", "example.com"),
        ("bücher.example", "xn--bcher-kva.example"),
        ("example.xn--fiqs8s", "example.xn--fiqs8s"),
        ("例え.テスト", "xn--r8jz45g.xn--zckzah"),
    ],
)
def test_normalize_host_accepts_ascii_and_punycode_idn_hostnames(
    host: str,
    expected: str,
) -> None:
    assert normalize_host(host, context="test host") == expected


@pytest.mark.parametrize("host", ["example.123", "example.xn--0"])
def test_normalize_host_rejects_non_alphabetic_non_punycode_tlds(host: str) -> None:
    with pytest.raises(ValueError, match="hostname"):
        normalize_host(host, context="test host")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com:8443/path", "example.com"),
        ("https://example.xn--fiqs8s/path", "example.xn--fiqs8s"),
        ("https://例え.テスト/path", "xn--r8jz45g.xn--zckzah"),
    ],
)
def test_validate_https_url_accepts_explicit_port_and_idn_hostnames(
    url: str,
    expected: str,
) -> None:
    assert validate_https_url(url, context="test url") == expected

"""Shared URL, hostname, and header-placeholder validation boundaries."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

HEADER_PLACEHOLDER = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
DOTENV_EXAMPLE_PLACEHOLDER = "SampleCompanyName AdminContact@<sample company domain>.com"

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def header_placeholder_variable(value: str) -> str | None:
    """Return the environment variable name for an exact ``${VAR}`` value."""
    match = HEADER_PLACEHOLDER.fullmatch(value)
    return None if match is None else match.group(1)


def is_dotenv_example_placeholder(value: str) -> bool:
    """Return whether a header value is still the literal ``.env.example`` sample."""
    return value.strip() == DOTENV_EXAMPLE_PLACEHOLDER


def normalize_host(host: str, *, context: str, reject_private: bool = True) -> str:
    """Normalize and validate an ASCII/IDNA hostname or IP address.

    IDN hostnames are converted to their ASCII-compatible (punycode) form. Both
    ASCII alphabetic TLDs (``example.com``) and punycode TLDs
    (``example.xn--fiqs8s``) are accepted.
    """
    candidate = host.strip().rstrip(".").lower()
    if not candidate:
        raise ValueError(f"{context} contains an empty hostname")

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        if reject_private and _is_forbidden_address(address):
            raise ValueError(
                f"{context} must not target a private, loopback, or link-local address"
            )
        return str(address)

    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"{context} contains an invalid hostname") from exc

    if len(ascii_host) > 253:
        raise ValueError(f"{context} contains a hostname that is too long")
    if any(_HOST_LABEL.fullmatch(label) is None for label in ascii_host.split(".")):
        raise ValueError(f"{context} contains an invalid hostname")
    labels = ascii_host.split(".")
    if len(labels) < 2 or not _is_valid_tld(labels[-1]):
        raise ValueError(f"{context} contains an invalid hostname")
    if reject_private and (ascii_host == "localhost" or ascii_host.endswith(_PRIVATE_SUFFIXES)):
        raise ValueError(f"{context} must not target a private hostname")
    return ascii_host


def validate_https_url(url: str, *, context: str) -> str:
    """Validate an HTTPS request URL and return its normalized hostname."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{context} has an invalid URL") from exc

    if parts.scheme.lower() != "https":
        raise ValueError(f"{context} URL must use https://")
    if not parts.netloc:
        raise ValueError(f"{context} URL must include a host")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError(f"{context} URL must not include embedded credentials")

    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{context} URL has an invalid port") from exc
    if port == 0:
        raise ValueError(f"{context} URL has an invalid port")

    host = parts.hostname
    if not host:
        raise ValueError(f"{context} URL must include a host")
    return normalize_host(host, context=context)


def _is_valid_tld(label: str) -> bool:
    """Accept ASCII alphabetic TLDs and ASCII-compatible IDN (punycode) TLDs."""
    if label.isalpha():
        return True
    if not label.startswith("xn--"):
        return False
    try:
        label.encode("ascii").decode("idna")
    except UnicodeError:
        return False
    return True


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


__all__ = [
    "DOTENV_EXAMPLE_PLACEHOLDER",
    "HEADER_PLACEHOLDER",
    "header_placeholder_variable",
    "is_dotenv_example_placeholder",
    "normalize_host",
    "validate_https_url",
]

"""Synchronous HTTP transport with boundary validation for upstream probes.

The transport is deliberately conservative: it never follows redirects on its
own, validates every URL before a connection is opened, retries at most once
per probe, and caps both declared and streamed response sizes.  All failure
diagnostics are sanitized: header values and raw payloads are never included
in exception messages.
"""

from __future__ import annotations

import ipaddress
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self
from urllib.parse import urljoin, urlsplit

import httpx

from source_canary.models import Settings, SourceProfile

MAX_REDIRECTS = 3
MAX_RETRY_AFTER_SECONDS = 10.0

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_STATUSES = frozenset({429, 503})
_HEADER_PLACEHOLDER = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_RETRY_AFTER_PATTERN = re.compile(r"^\d+(?:\.\d+)?$")
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_BINARY_MAGIC = (
    b"%PDF-",
    b"PK\x03\x04",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"\x1f\x8b",
)
_NON_TEXT_CONTENT_TYPES = frozenset(
    {
        "application/pdf",
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/octet-stream",
    }
)
_NON_TEXT_CONTENT_TYPE_PREFIXES = ("image/", "audio/", "video/", "font/")

SleepFunction = Callable[[float], None]
MonotonicFunction = Callable[[], float]


class ProbeError(RuntimeError):
    """Base class for a probe failure with sanitized response context."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
        elapsed_seconds: float = 0.0,
        response_bytes: int = 0,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers: dict[str, str] = {
            name.lower(): value for name, value in (headers or {}).items()
        }
        self.elapsed_seconds = elapsed_seconds
        self.response_bytes = response_bytes


class TransportUnavailable(ProbeError):
    """The upstream could not be probed at the transport boundary."""


class UnexpectedStatus(TransportUnavailable):
    """The upstream returned a status other than 200 or 304."""


class InvalidRequestUrl(TransportUnavailable):
    """A URL failed scheme, host, credential, or allowlist validation."""


class DisallowedRedirect(TransportUnavailable):
    """A redirect hop was missing or violated the boundary policy."""


class MissingHeaderEnvironment(TransportUnavailable):
    """A ``${VAR}`` header placeholder has no usable environment value."""


class RetryAfterTooLong(TransportUnavailable):
    """The upstream asked for a retry delay beyond the bounded policy."""


class ResponseTooLarge(TransportUnavailable):
    """The response exceeded ``settings.max_response_bytes``."""


class PayloadRejected(ProbeError):
    """A 200 response payload failed boundary validation."""

    failure: Literal["parse_error", "transport_unavailable"]

    def __init__(
        self,
        message: str,
        *,
        failure: Literal["parse_error", "transport_unavailable"],
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
        elapsed_seconds: float = 0.0,
        response_bytes: int = 0,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            headers=headers,
            elapsed_seconds=elapsed_seconds,
            response_bytes=response_bytes,
        )
        self.failure = failure


@dataclass(frozen=True, slots=True)
class RedirectHop:
    """A redirect response observed while following a probe.

    ``url`` is the URL that returned the redirect, ``status_code`` is its
    status, and ``location`` is the fully resolved redirect target.
    """

    url: str
    status_code: int
    location: str


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """A complete, bounded HTTP response for one probe."""

    requested_url: str
    final_url: str
    status_code: int
    headers: Mapping[str, str]
    content: bytes
    elapsed_seconds: float
    redirects: tuple[RedirectHop, ...]

    @property
    def not_modified(self) -> bool:
        return self.status_code == 304

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag")

    @property
    def last_modified(self) -> str | None:
        return self.headers.get("last-modified")

    @property
    def content_type(self) -> str | None:
        return self.headers.get("content-type")


@dataclass(frozen=True, slots=True)
class _Attempt:
    status_code: int
    headers: dict[str, str]
    content: bytes
    elapsed_seconds: float


def parse_retry_after(value: str | None) -> float | None:
    """Parse a delta-seconds ``Retry-After`` value.

    HTTP-date values and malformed or negative deltas return ``None`` so the
    caller can fall back to ``settings.min_interval_seconds``.
    """
    if value is None:
        return None
    candidate = value.strip()
    if _RETRY_AFTER_PATTERN.fullmatch(candidate) is None:
        return None
    seconds = float(candidate)
    if seconds < 0:
        return None
    return seconds


def validate_payload(
    profile: SourceProfile,
    content: bytes,
    content_type: str | None,
) -> None:
    """Reject empty, binary, or structurally wrong 200 payloads.

    This is a cheap transport-level sniff only; contract extraction and full
    parsing remain the evaluator's responsibility.
    """
    if not content or not content.strip():
        raise PayloadRejected(
            "response body is empty",
            failure="parse_error",
            response_bytes=len(content),
        )

    normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
    if _is_non_text_content_type(normalized_type):
        raise PayloadRejected(
            "response Content-Type is not textual",
            failure="transport_unavailable",
            response_bytes=len(content),
        )

    if any(content.startswith(magic) for magic in _BINARY_MAGIC) or b"\x00" in content:
        raise PayloadRejected(
            "response body contains binary content",
            failure="parse_error",
            response_bytes=len(content),
        )

    stripped = content.lstrip()
    if profile.kind == "json":
        if not stripped.startswith((b"{", b"[")):
            raise PayloadRejected(
                "JSON response does not start with an object or array",
                failure="parse_error",
                response_bytes=len(content),
            )
        return

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PayloadRejected(
            "HTML response is not valid UTF-8",
            failure="parse_error",
            response_bytes=len(content),
        ) from exc

    if not text.lstrip().startswith("<"):
        raise PayloadRejected(
            "HTML response does not start with markup",
            failure="parse_error",
            response_bytes=len(content),
        )


class HttpTransport:
    """Synchronous ``httpx`` transport with manual redirects and boundaries."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.Client | None = None,
        sleep: SleepFunction = time.sleep,
        monotonic: MonotonicFunction = time.monotonic,
        environ: Mapping[str, str] | None = None,
        allowed_hosts: Iterable[str] | None = None,
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._monotonic = monotonic
        self._environ = dict(os.environ) if environ is None else dict(environ)

        allowlist = {_normalize_allowlist_host(host) for host in settings.allowed_hosts}
        if allowed_hosts is not None:
            allowlist.update(_normalize_allowlist_host(host) for host in allowed_hosts)
        self._allowed_hosts = frozenset(allowlist)

        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(
                timeout=settings.timeout_seconds,
                follow_redirects=False,
                trust_env=False,
            )
        )
        self._last_request_at: dict[str, float] = {}
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the owned client exactly once; never close an injected client."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            self._client.close()

    def fetch(
        self,
        profile: SourceProfile,
        *,
        conditional_headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        """Fetch one profile and return a bounded 200 or 304 response."""
        requested_url, host = self._validate_request_url(profile.url)
        headers = self._build_headers(profile, conditional_headers)

        current_url = requested_url
        redirects: list[RedirectHop] = []
        elapsed_seconds = 0.0
        retried = False
        retry_credit = 0.0

        while True:
            self._wait_for_host(host, credited_seconds=retry_credit)
            retry_credit = 0.0
            request_started = self._monotonic()

            try:
                attempt = self._request_once(current_url, headers, profile, elapsed_seconds)
            except httpx.TransportError as exc:
                elapsed_seconds += self._monotonic() - request_started
                if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)) and not retried:
                    delay = self._settings.min_interval_seconds
                    self._sleep(delay)
                    retry_credit = delay
                    retried = True
                    continue
                raise TransportUnavailable(
                    "upstream request failed at the transport layer",
                    elapsed_seconds=elapsed_seconds,
                ) from exc

            elapsed_seconds = attempt.elapsed_seconds

            if attempt.status_code in _REDIRECT_STATUSES:
                hop, current_url, host = self._redirect_target(attempt, current_url, redirects)
                redirects.append(hop)
                continue

            if attempt.status_code in _RETRYABLE_STATUSES:
                retry_after = parse_retry_after(attempt.headers.get("retry-after"))
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                    raise RetryAfterTooLong(
                        "upstream Retry-After exceeds the bounded retry delay",
                        status_code=attempt.status_code,
                        headers=attempt.headers,
                        elapsed_seconds=attempt.elapsed_seconds,
                    )
                if retried:
                    raise UnexpectedStatus(
                        f"upstream returned HTTP {attempt.status_code} after the single retry",
                        status_code=attempt.status_code,
                        headers=attempt.headers,
                        elapsed_seconds=attempt.elapsed_seconds,
                    )
                delay = min(
                    max(
                        retry_after if retry_after is not None else 0.0,
                        self._settings.min_interval_seconds,
                    ),
                    MAX_RETRY_AFTER_SECONDS,
                )
                self._sleep(delay)
                retry_credit = delay
                retried = True
                continue

            if attempt.status_code not in (200, 304):
                raise UnexpectedStatus(
                    f"upstream returned unexpected HTTP status {attempt.status_code}",
                    status_code=attempt.status_code,
                    headers=attempt.headers,
                    elapsed_seconds=attempt.elapsed_seconds,
                )

            return HttpResponse(
                requested_url=requested_url,
                final_url=current_url,
                status_code=attempt.status_code,
                headers=attempt.headers,
                content=attempt.content,
                elapsed_seconds=attempt.elapsed_seconds,
                redirects=tuple(redirects),
            )

    def _request_once(
        self,
        url: str,
        headers: Mapping[str, str],
        profile: SourceProfile,
        elapsed_before: float,
    ) -> _Attempt:
        started = self._monotonic()
        with self._client.stream(
            "GET",
            url,
            headers=headers,
            timeout=self._settings.timeout_seconds,
            follow_redirects=False,
        ) as response:
            response_headers = {name.lower(): value for name, value in response.headers.items()}
            status_code = response.status_code

            if status_code != 200:
                elapsed_seconds = elapsed_before + (self._monotonic() - started)
                return _Attempt(
                    status_code=status_code,
                    headers=response_headers,
                    content=b"",
                    elapsed_seconds=elapsed_seconds,
                )

            declared_length = _declared_content_length(response_headers)
            if declared_length is not None and declared_length > self._settings.max_response_bytes:
                elapsed_seconds = elapsed_before + (self._monotonic() - started)
                raise ResponseTooLarge(
                    "response Content-Length exceeds max_response_bytes",
                    status_code=status_code,
                    headers=response_headers,
                    elapsed_seconds=elapsed_seconds,
                )

            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > self._settings.max_response_bytes:
                    elapsed_seconds = elapsed_before + (self._monotonic() - started)
                    raise ResponseTooLarge(
                        "response body exceeds max_response_bytes",
                        status_code=status_code,
                        headers=response_headers,
                        elapsed_seconds=elapsed_seconds,
                        response_bytes=len(body),
                    )

            content = bytes(body)
            elapsed_seconds = elapsed_before + (self._monotonic() - started)

        try:
            validate_payload(profile, content, response_headers.get("content-type"))
        except PayloadRejected as exc:
            raise PayloadRejected(
                str(exc),
                failure=exc.failure,
                status_code=status_code,
                headers=response_headers,
                elapsed_seconds=elapsed_seconds,
                response_bytes=len(content),
            ) from None

        return _Attempt(
            status_code=status_code,
            headers=response_headers,
            content=content,
            elapsed_seconds=elapsed_seconds,
        )

    def _redirect_target(
        self,
        attempt: _Attempt,
        current_url: str,
        redirects: list[RedirectHop],
    ) -> tuple[RedirectHop, str, str]:
        location = attempt.headers.get("location")
        if not location or not location.strip():
            raise DisallowedRedirect(
                "redirect response is missing a Location header",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            )

        if len(redirects) >= MAX_REDIRECTS:
            raise DisallowedRedirect(
                f"redirect limit of {MAX_REDIRECTS} hops exceeded",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            )

        target = urljoin(current_url, location.strip())
        try:
            target_url, target_host = self._validate_request_url(target)
        except InvalidRequestUrl as exc:
            raise DisallowedRedirect(
                f"redirect target rejected: {exc}",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            ) from None

        hop = RedirectHop(
            url=current_url,
            status_code=attempt.status_code,
            location=target_url,
        )
        return hop, target_url, target_host

    def _build_headers(
        self,
        profile: SourceProfile,
        conditional_headers: Mapping[str, str] | None,
    ) -> dict[str, str]:
        merged: dict[str, tuple[str, str]] = {}

        def put(name: str, value: str) -> None:
            merged[name.lower()] = (name, value)

        put("User-Agent", self._settings.user_agent)
        for name, value in profile.headers.items():
            put(name, value)
        if conditional_headers is not None:
            for name, value in conditional_headers.items():
                put(name, value)

        resolved: dict[str, str] = {}
        for name, value in merged.values():
            placeholder = _HEADER_PLACEHOLDER.fullmatch(value)
            if placeholder is not None:
                variable = placeholder.group(1)
                replacement = self._environ.get(variable)
                if replacement is None or not replacement.strip():
                    raise MissingHeaderEnvironment(
                        f"header {name!r} requires environment variable {variable!r}, "
                        "which is unset or empty"
                    )
                value = replacement
            resolved[name] = value
        return resolved

    def _wait_for_host(self, host: str, *, credited_seconds: float = 0.0) -> None:
        now = self._monotonic()
        last_started = self._last_request_at.get(host)
        if last_started is not None:
            elapsed = max(0.0, now - last_started, credited_seconds)
            remaining = self._settings.min_interval_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at[host] = self._monotonic()

    def _validate_request_url(self, url: str) -> tuple[str, str]:
        try:
            parts = urlsplit(url)
        except ValueError as exc:
            raise InvalidRequestUrl("request URL is not a valid URL") from exc

        if parts.scheme.lower() != "https":
            raise InvalidRequestUrl("request URL must use https://")
        if not parts.netloc:
            raise InvalidRequestUrl("request URL must include a host")
        if "@" in parts.netloc or parts.username is not None or parts.password is not None:
            raise InvalidRequestUrl("request URL must not include embedded credentials")

        try:
            _ = parts.port
        except ValueError as exc:
            raise InvalidRequestUrl("request URL has an invalid port") from exc

        raw_host = parts.hostname
        if not raw_host:
            raise InvalidRequestUrl("request URL must include a host")

        try:
            host = _normalize_host(raw_host, reject_private=True)
        except ValueError as exc:
            raise InvalidRequestUrl("request URL target is not permitted") from exc

        if host not in self._allowed_hosts:
            raise InvalidRequestUrl("request URL host is not present in the allowlist")
        return url, host


def _is_non_text_content_type(content_type: str) -> bool:
    if not content_type:
        return False
    return content_type in _NON_TEXT_CONTENT_TYPES or content_type.startswith(
        _NON_TEXT_CONTENT_TYPE_PREFIXES
    )


def _declared_content_length(headers: Mapping[str, str]) -> int | None:
    raw_length = headers.get("content-length")
    if raw_length is None:
        return None
    try:
        declared = int(raw_length)
    except ValueError:
        return None
    return declared if declared >= 0 else None


def _normalize_allowlist_host(host: str) -> str:
    try:
        return _normalize_host(host, reject_private=False)
    except ValueError as exc:
        raise ValueError("allowed_hosts contains an invalid hostname") from exc


def _normalize_host(host: str, *, reject_private: bool) -> str:
    candidate = host.strip().rstrip(".").lower()
    if not candidate:
        raise ValueError("empty hostname")

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        if reject_private and _is_forbidden_address(address):
            raise ValueError("private, loopback, link-local, or unspecified address")
        return str(address)

    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("invalid hostname") from exc

    if len(ascii_host) > 253:
        raise ValueError("hostname is too long")
    if any(_HOST_LABEL.fullmatch(label) is None for label in ascii_host.split(".")):
        raise ValueError("invalid hostname")
    if reject_private and (ascii_host == "localhost" or ascii_host.endswith(".localhost")):
        raise ValueError("localhost is not permitted")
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
        or address.is_unspecified
        or address.is_reserved
        or address.is_multicast
    )


__all__ = [
    "DisallowedRedirect",
    "HttpResponse",
    "HttpTransport",
    "InvalidRequestUrl",
    "MissingHeaderEnvironment",
    "PayloadRejected",
    "ProbeError",
    "RedirectHop",
    "ResponseTooLarge",
    "RetryAfterTooLong",
    "TransportUnavailable",
    "UnexpectedStatus",
    "parse_retry_after",
    "validate_payload",
]

"""Synchronous HTTP transport with boundary validation for upstream probes.

The transport is deliberately conservative: it never follows redirects on its
own, validates every URL before a connection is opened, retries at most once
per probe, and caps both declared and streamed response sizes.  All failure
diagnostics are sanitized: header values and raw payloads are never included
in exception messages.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self
from urllib.parse import urljoin

import httpx

from source_canary.boundary import (
    header_placeholder_variable,
    is_dotenv_example_placeholder,
    normalize_host,
    validate_https_url,
)
from source_canary.models import Settings, SourceProfile

MAX_REDIRECTS = 3
MAX_RETRY_AFTER_SECONDS = 10.0

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_STATUSES = frozenset({429, 503})
_RETRY_AFTER_PATTERN = re.compile(r"^\d+(?:\.\d+)?$")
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


class TransportUnavailable(RuntimeError):
    """The upstream could not be probed at the transport boundary."""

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


class PayloadRejected(TransportUnavailable):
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
class HttpResponse:
    """The evaluated fields of one bounded HTTP response for a probe."""

    status_code: int
    content: bytes
    elapsed_seconds: float
    etag: str | None
    last_modified: str | None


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
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._monotonic = monotonic
        self._environ = dict(os.environ) if environ is None else dict(environ)
        self._allowed_hosts = frozenset(
            _normalize_allowlist_host(host) for host in settings.allowed_hosts
        )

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
        redirect_count = 0
        elapsed_seconds = 0.0
        retried = False
        retry_credit = 0.0

        while True:
            self._wait_for_host(host, credited_seconds=retry_credit)
            retry_credit = 0.0
            request_started = self._monotonic()

            try:
                attempt = self._request_once(
                    current_url,
                    headers,
                    profile,
                    elapsed_before=elapsed_seconds,
                )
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
                current_url, host = self._redirect_target(attempt, current_url, redirect_count)
                redirect_count += 1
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
                status_code=attempt.status_code,
                content=attempt.content,
                elapsed_seconds=attempt.elapsed_seconds,
                etag=attempt.headers.get("etag"),
                last_modified=attempt.headers.get("last-modified"),
            )

    def _request_once(
        self,
        url: str,
        headers: Mapping[str, str],
        profile: SourceProfile,
        *,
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
        redirect_count: int,
    ) -> tuple[str, str]:
        location = attempt.headers.get("location")
        if not location or not location.strip():
            raise DisallowedRedirect(
                "redirect response is missing a Location header",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            )

        if redirect_count >= MAX_REDIRECTS:
            raise DisallowedRedirect(
                f"redirect limit of {MAX_REDIRECTS} hops exceeded",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            )

        target = urljoin(current_url, location.strip())
        try:
            return self._validate_request_url(target)
        except InvalidRequestUrl as exc:
            raise DisallowedRedirect(
                f"redirect target rejected: {exc}",
                status_code=attempt.status_code,
                headers=attempt.headers,
                elapsed_seconds=attempt.elapsed_seconds,
            ) from None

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
            variable = header_placeholder_variable(value)
            if variable is not None:
                replacement = self._environ.get(variable)
                if replacement is None or not replacement.strip():
                    raise MissingHeaderEnvironment(
                        f"header {name!r} requires environment variable {variable!r}, "
                        "which is unset or empty"
                    )
                if is_dotenv_example_placeholder(replacement):
                    raise MissingHeaderEnvironment(
                        f"header {name!r} requires environment variable {variable!r}, "
                        "which still contains the .env.example sample placeholder"
                    )
                value = replacement
            elif is_dotenv_example_placeholder(value):
                raise MissingHeaderEnvironment(
                    f"header {name!r} still contains the .env.example sample placeholder"
                )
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
            host = validate_https_url(url, context="request")
        except ValueError as exc:
            raise InvalidRequestUrl(str(exc)) from exc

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
        return normalize_host(host, context="allowed_hosts", reject_private=False)
    except ValueError as exc:
        raise ValueError("allowed_hosts contains an invalid hostname") from exc


__all__ = [
    "DisallowedRedirect",
    "HttpResponse",
    "HttpTransport",
    "InvalidRequestUrl",
    "MissingHeaderEnvironment",
    "PayloadRejected",
    "ResponseTooLarge",
    "RetryAfterTooLong",
    "TransportUnavailable",
    "UnexpectedStatus",
    "parse_retry_after",
    "validate_payload",
]

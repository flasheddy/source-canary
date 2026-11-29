"""Tests for the synchronous HTTP transport and its boundary validation."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from typing import Literal, cast

import httpx
import pytest

from source_canary.http import (
    DisallowedRedirect,
    HttpTransport,
    InvalidRequestUrl,
    MissingHeaderEnvironment,
    PayloadRejected,
    RedirectHop,
    ResponseTooLarge,
    RetryAfterTooLong,
    TransportUnavailable,
    UnexpectedStatus,
    parse_retry_after,
    validate_payload,
)
from source_canary.models import FieldSpec, Settings, SourceProfile, TierSpec

Handler = Callable[[httpx.Request], httpx.Response]
PayloadKind = Literal["html", "json"]

JSON_PAYLOAD = b'{"items": [{"id": "1"}]}'
HTML_PAYLOAD = b"<!doctype html><html><body><p>ok</p></body></html>"


class FakeClock:
    """Deterministic monotonic clock whose ``sleep`` advances time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class StaticClock(FakeClock):
    """A fake clock that records sleeps without advancing its monotonic time."""

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def make_settings(
    *,
    user_agent: str = "canary/1.0",
    timeout_seconds: float = 5.0,
    min_interval_seconds: float = 1.0,
    max_response_bytes: int = 1_048_576,
    allowed_hosts: tuple[str, ...] = ("api.example.com", "cdn.example.org"),
) -> Settings:
    return Settings(
        user_agent=user_agent,
        timeout_seconds=timeout_seconds,
        min_interval_seconds=min_interval_seconds,
        max_response_bytes=max_response_bytes,
        allowed_hosts=allowed_hosts,
    )


def make_profile(
    *,
    url: str = "https://api.example.com/data.json",
    kind: str = "json",
    headers: Mapping[str, str] | None = None,
) -> SourceProfile:
    return SourceProfile(
        name="Example",
        url=url,
        kind=cast("PayloadKind", kind),
        min_items=1,
        warn_low_items=1,
        max_items=10,
        headers=dict(headers or {}),
        tiers=(TierSpec(tier=1, selector="items", description="primary"),),
        fields=(FieldSpec(name="id", selector="id", field_type="string", required=True),),
    )


def make_client(handler: Handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )


@contextmanager
def transport_for(
    handler: Handler,
    *,
    settings: Settings | None = None,
    clock: FakeClock | None = None,
    environ: Mapping[str, str] | None = None,
    allowed_hosts: tuple[str, ...] | None = None,
) -> Generator[tuple[HttpTransport, httpx.Client, FakeClock]]:
    active_clock = clock if clock is not None else FakeClock()
    client = make_client(handler)
    try:
        with HttpTransport(
            settings if settings is not None else make_settings(),
            client=client,
            sleep=active_clock.sleep,
            monotonic=active_clock.monotonic,
            environ=environ,
            allowed_hosts=allowed_hosts,
        ) as transport:
            yield transport, client, active_clock
    finally:
        client.close()


def json_response(
    payload: bytes = JSON_PAYLOAD,
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    merged = {"content-type": "application/json"}
    if headers is not None:
        for name, value in headers.items():
            merged[name.lower()] = value
    return httpx.Response(status_code, headers=merged, content=payload)


def html_response(
    payload: bytes = HTML_PAYLOAD,
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    merged = {"content-type": "text/html; charset=utf-8"}
    if headers is not None:
        for name, value in headers.items():
            merged[name.lower()] = value
    return httpx.Response(status_code, headers=merged, content=payload)


class ChunkStream(httpx.SyncByteStream):
    """A response stream without a ``Content-Length`` header."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks


# --- Success paths ---------------------------------------------------------


def test_fetch_returns_json_payload() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return json_response()

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(make_profile())

    assert response.requested_url == "https://api.example.com/data.json"
    assert response.final_url == "https://api.example.com/data.json"
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.content == JSON_PAYLOAD
    assert response.redirects == ()
    assert response.elapsed_seconds == pytest.approx(0.0)
    assert response.not_modified is False
    assert len(requests) == 1
    assert requests[0].method == "GET"


def test_fetch_returns_html_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return html_response()

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(
            make_profile(url="https://api.example.com/page.html", kind="html")
        )

    assert response.status_code == 200
    assert response.content == HTML_PAYLOAD
    assert response.content_type == "text/html; charset=utf-8"
    assert response.not_modified is False


def test_not_modified_returns_empty_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"v1"'
        assert request.headers["if-modified-since"] == "Wed, 21 Oct 2015 07:28:00 GMT"
        return httpx.Response(
            304,
            headers={
                "etag": '"v2"',
                "last-modified": "Thu, 22 Oct 2015 07:28:00 GMT",
            },
        )

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(
            make_profile(),
            conditional_headers={
                "If-None-Match": '"v1"',
                "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT",
            },
        )

    assert response.status_code == 304
    assert response.not_modified is True
    assert response.content == b""
    assert response.etag == '"v2"'
    assert response.last_modified == "Thu, 22 Oct 2015 07:28:00 GMT"


def test_default_user_agent_is_sent() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return json_response()

    with transport_for(handler, settings=make_settings(user_agent="test-agent/9")) as (
        transport,
        _,
        _,
    ):
        transport.fetch(make_profile())

    assert seen == ["test-agent/9"]


def test_profile_headers_merge_and_conditional_headers_override() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response()

    profile = make_profile(
        headers={
            "X-Source": "source",
            "X-Both": "source",
            "User-Agent": "source-agent/1",
        }
    )
    conditional = {"X-Both": "conditional", "If-None-Match": '"abc"'}
    profile_headers_before = dict(profile.headers)
    conditional_before = dict(conditional)

    with transport_for(handler) as (transport, _, _):
        transport.fetch(profile, conditional_headers=conditional)

    assert seen[0].headers["x-source"] == "source"
    assert seen[0].headers["x-both"] == "conditional"
    assert seen[0].headers["if-none-match"] == '"abc"'
    assert seen[0].headers["user-agent"] == "source-agent/1"
    assert dict(profile.headers) == profile_headers_before
    assert conditional == conditional_before


def test_header_environment_expansion() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response()

    profile = make_profile(
        headers={
            "X-Api-Key": "${SEC_TOKEN}",
            "User-Agent": "${SEC_USER_AGENT}",
        }
    )
    with transport_for(
        handler,
        environ={"SEC_TOKEN": "token-123", "SEC_USER_AGENT": "canary-env/1"},
    ) as (transport, _, _):
        transport.fetch(profile)

    assert seen[0].headers["x-api-key"] == "token-123"
    assert seen[0].headers["user-agent"] == "canary-env/1"


@pytest.mark.parametrize(
    "environment",
    [
        pytest.param({}, id="missing"),
        pytest.param({"SEC_TOKEN": ""}, id="empty"),
        pytest.param({"SEC_TOKEN": "   "}, id="whitespace"),
    ],
)
def test_missing_header_environment_raises(environment: dict[str, str]) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return json_response()

    profile = make_profile(headers={"X-Api-Key": "${SEC_TOKEN}"})

    with (
        transport_for(handler, environ=environment) as (transport, _, _),
        pytest.raises(MissingHeaderEnvironment) as exc_info,
    ):
        transport.fetch(profile)

    message = str(exc_info.value)
    assert "X-Api-Key" in message
    assert "SEC_TOKEN" in message
    assert requests == []


# --- Retries and Retry-After ----------------------------------------------


def test_retry_after_429_sleeps_and_succeeds() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "2"})
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        response = transport.fetch(make_profile())

    assert response.status_code == 200
    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([2.0])


def test_retry_after_429_twice_raises() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "1"})
        return httpx.Response(503)

    with (
        transport_for(handler) as (transport, _, clock),
        pytest.raises(UnexpectedStatus) as exc_info,
    ):
        transport.fetch(make_profile())

    assert exc_info.value.status_code == 503
    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([1.0])


def test_retry_after_too_long_raises_without_sleeping() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, headers={"retry-after": "11"})

    with (
        transport_for(handler) as (transport, _, clock),
        pytest.raises(RetryAfterTooLong) as exc_info,
    ):
        transport.fetch(make_profile())

    error = exc_info.value
    assert error.status_code == 503
    assert error.headers["retry-after"] == "11"
    assert "11" not in str(error)
    assert len(calls) == 1
    assert clock.sleeps == []


def test_invalid_retry_after_falls_back_to_min_interval() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "soon"})
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        response = transport.fetch(make_profile())

    assert response.status_code == 200
    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([1.0])


def test_retry_sleep_is_not_doubled_by_rate_limiter() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "2"})
        return json_response()

    with transport_for(handler, clock=StaticClock()) as (transport, _, clock):
        response = transport.fetch(make_profile())

    assert response.status_code == 200
    assert clock.sleeps == pytest.approx([2.0])


def test_capped_retry_sleep_is_topped_up_to_min_interval() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return json_response()

    settings = make_settings(min_interval_seconds=20.0)
    with transport_for(handler, settings=settings, clock=StaticClock()) as (
        transport,
        _,
        clock,
    ):
        response = transport.fetch(make_profile())

    assert response.status_code == 200
    assert clock.sleeps == pytest.approx([10.0, 10.0])


@pytest.mark.parametrize(
    "error_type",
    [
        pytest.param(httpx.ConnectTimeout, id="timeout"),
        pytest.param(httpx.ConnectError, id="connect-error"),
    ],
)
def test_transient_error_retries_once_and_succeeds(
    error_type: type[httpx.TransportError],
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise error_type("transient failure")
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        response = transport.fetch(make_profile())

    assert response.status_code == 200
    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([1.0])


def test_transient_error_twice_raises_transport_unavailable() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectTimeout("transient failure")

    with transport_for(handler) as (transport, _, clock), pytest.raises(TransportUnavailable):
        transport.fetch(make_profile())

    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([1.0])


def test_retry_budget_is_global_across_redirect_hops() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/start":
            if calls.count("/start") == 1:
                return httpx.Response(429, headers={"retry-after": "0"})
            return httpx.Response(302, headers={"location": "/next"})
        return httpx.Response(503)

    with transport_for(handler) as (transport, _, _), pytest.raises(UnexpectedStatus):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert calls == ["/start", "/start", "/next"]


# --- Redirects -------------------------------------------------------------


def test_same_host_redirect_is_followed_and_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/next"})
        return json_response()

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(make_profile(url="https://api.example.com/start"))

    assert response.requested_url == "https://api.example.com/start"
    assert response.final_url == "https://api.example.com/next"
    assert response.redirects == (
        RedirectHop(
            url="https://api.example.com/start",
            status_code=301,
            location="https://api.example.com/next",
        ),
    )


def test_relative_location_is_resolved() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/start":
            return httpx.Response(302, headers={"location": "../next"})
        return json_response()

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(make_profile(url="https://api.example.com/v1/start"))

    assert response.final_url == "https://api.example.com/next"
    assert response.redirects[0].location == "https://api.example.com/next"


def test_four_redirects_raise_disallowed_redirect() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        index = int(request.url.path.removeprefix("/"))
        if index < 4:
            return httpx.Response(302, headers={"location": f"/{index + 1}"})
        return json_response()

    with transport_for(handler) as (transport, _, _), pytest.raises(DisallowedRedirect):
        transport.fetch(make_profile(url="https://api.example.com/0"))

    assert calls == ["/0", "/1", "/2", "/3"]


def test_missing_location_raises_disallowed_redirect() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(302)

    with transport_for(handler) as (transport, _, _), pytest.raises(DisallowedRedirect):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert calls == ["/start"]


def test_redirect_to_http_raises_disallowed_redirect() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(301, headers={"location": "http://api.example.com/next"})

    with transport_for(handler) as (transport, _, _), pytest.raises(DisallowedRedirect):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert calls == ["/start"]


def test_redirect_to_non_allowlisted_host_raises_disallowed_redirect() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(301, headers={"location": "https://evil.example.net/next"})

    with transport_for(handler) as (transport, _, _), pytest.raises(DisallowedRedirect):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert calls == ["/start"]


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("https://127.0.0.1/next", id="ipv4-loopback"),
        pytest.param("https://10.0.0.5/next", id="ipv4-private"),
        pytest.param("https://169.254.1.1/next", id="ipv4-link-local"),
        pytest.param("https://0.0.0.0/next", id="ipv4-unspecified"),
        pytest.param("https://[::1]/next", id="ipv6-loopback"),
        pytest.param("https://localhost/next", id="localhost"),
    ],
)
def test_redirect_to_private_or_loopback_host_raises_disallowed_redirect(location: str) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": location})
        raise AssertionError("redirect target must never be contacted")

    with transport_for(handler) as (transport, _, _), pytest.raises(DisallowedRedirect):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert calls == ["/start"]


def test_allowed_hosts_argument_extends_allowlist() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "https://cdn.example.org/next"})
        return json_response()

    settings = make_settings(allowed_hosts=("api.example.com",))
    with transport_for(handler, settings=settings, allowed_hosts=("cdn.example.org",)) as (
        transport,
        _,
        _,
    ):
        response = transport.fetch(make_profile(url="https://api.example.com/start"))

    assert response.final_url == "https://cdn.example.org/next"


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://api.example.com/data", id="http"),
        pytest.param("https://user:secret@api.example.com/data", id="credentials"),
        pytest.param("https://127.0.0.1/data", id="loopback"),
        pytest.param("https://localhost/data", id="localhost"),
        pytest.param("https://evil.example.net/data", id="non-allowlisted"),
    ],
)
def test_invalid_initial_url_raises_invalid_request_url(url: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return json_response()

    with (
        transport_for(handler) as (transport, _, _),
        pytest.raises(InvalidRequestUrl) as exc_info,
    ):
        transport.fetch(make_profile(url=url))

    assert requests == []
    assert "secret" not in str(exc_info.value)


# --- Size caps -------------------------------------------------------------


def test_content_length_above_cap_raises_response_too_large() -> None:
    payload = b'{"data":"' + b"a" * 2_000 + b'"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, content=payload)

    settings = make_settings(max_response_bytes=1024)
    with (
        transport_for(handler, settings=settings) as (transport, _, clock),
        pytest.raises(ResponseTooLarge) as exc_info,
    ):
        transport.fetch(make_profile())

    error = exc_info.value
    assert error.status_code == 200
    assert error.response_bytes == 0
    assert error.headers["content-length"] == str(len(payload))
    assert clock.sleeps == []


def test_streamed_body_above_cap_raises_response_too_large() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=ChunkStream((b'{"data":"', b"a" * 600, b"a" * 600, b'"}')),
        )

    settings = make_settings(max_response_bytes=1024)
    with (
        transport_for(handler, settings=settings) as (transport, _, _),
        pytest.raises(ResponseTooLarge) as exc_info,
    ):
        transport.fetch(make_profile())

    error = exc_info.value
    assert error.status_code == 200
    assert error.response_bytes == 1209
    assert "content-length" not in error.headers


# --- Rate limiting ---------------------------------------------------------


def test_same_host_rate_limit_uses_remaining_interval() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        transport.fetch(make_profile())
        transport.fetch(make_profile())

    assert len(calls) == 2
    assert clock.sleeps == pytest.approx([1.0])


def test_different_hosts_have_independent_rate_limits() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        transport.fetch(make_profile(url="https://api.example.com/a.json"))
        transport.fetch(make_profile(url="https://cdn.example.org/b.json"))
        transport.fetch(make_profile(url="https://api.example.com/a.json"))

    assert calls == ["api.example.com", "cdn.example.org", "api.example.com"]
    assert clock.sleeps == pytest.approx([1.0])


def test_redirect_hops_obey_rate_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/next"})
        return json_response()

    with transport_for(handler) as (transport, _, clock):
        transport.fetch(make_profile(url="https://api.example.com/start"))

    assert clock.sleeps == pytest.approx([1.0])


def test_elapsed_seconds_sums_requests_and_excludes_sleeps() -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        clock.now += 0.25
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/next"})
        return json_response()

    with transport_for(handler, clock=clock) as (transport, _, active_clock):
        response = transport.fetch(make_profile(url="https://api.example.com/start"))

    assert response.elapsed_seconds == pytest.approx(0.5)
    assert active_clock.sleeps == pytest.approx([0.75])


# --- Status and property behavior -----------------------------------------


@pytest.mark.parametrize(
    "status_code",
    [pytest.param(404, id="not-found"), pytest.param(500, id="server-error")],
)
def test_unexpected_status_raises(status_code: int) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status_code, content=b"nope")

    with (
        transport_for(handler) as (transport, _, clock),
        pytest.raises(UnexpectedStatus) as exc_info,
    ):
        transport.fetch(make_profile())

    assert exc_info.value.status_code == status_code
    assert len(calls) == 1
    assert clock.sleeps == []


def test_response_properties_read_lowercased_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            headers={
                "ETag": '"v1"',
                "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT",
                "Content-Type": "application/json; charset=utf-8",
            }
        )

    with transport_for(handler) as (transport, _, _):
        response = transport.fetch(make_profile())

    assert response.etag == '"v1"'
    assert response.last_modified == "Wed, 21 Oct 2015 07:28:00 GMT"
    assert response.content_type == "application/json; charset=utf-8"
    assert "etag" in response.headers
    assert "ETag" not in response.headers
    assert response.not_modified is False


# --- parse_retry_after ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("2", 2.0, id="integer"),
        pytest.param("2.5", 2.5, id="float"),
        pytest.param(" 3 ", 3.0, id="whitespace"),
        pytest.param("0", 0.0, id="zero"),
        pytest.param("abc", None, id="invalid"),
        pytest.param("", None, id="empty"),
        pytest.param("1e3", None, id="exponent"),
        pytest.param("+2", None, id="signed"),
        pytest.param("nan", None, id="nan"),
        pytest.param("inf", None, id="infinity"),
        pytest.param("-5", None, id="negative"),
        pytest.param("Wed, 21 Oct 2015 07:28:00 GMT", None, id="http-date"),
        pytest.param(None, None, id="none"),
    ],
)
def test_parse_retry_after(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value) == expected


# --- validate_payload -------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "content", "content_type"),
    [
        pytest.param("json", b' \n {"items": []} ', "application/json", id="json-object"),
        pytest.param("json", b"[1, 2, 3]", "application/json; charset=utf-8", id="json-array"),
        pytest.param("html", b" \n<!doctype html><html></html>", "text/html", id="html"),
        pytest.param("html", b"<div></div>", None, id="html-no-content-type"),
    ],
)
def test_validate_payload_accepts_text_payloads(
    kind: str,
    content: bytes,
    content_type: str | None,
) -> None:
    validate_payload(make_profile(kind=kind), content, content_type)


@pytest.mark.parametrize(
    ("kind", "content"),
    [
        pytest.param("json", b'"hello"', id="json-string"),
        pytest.param("json", b"null", id="json-null"),
        pytest.param("html", b"hello <html>", id="html-text"),
        pytest.param("html", b'{"not": "html"}', id="html-json"),
    ],
)
def test_validate_payload_rejects_wrong_first_byte(kind: str, content: bytes) -> None:
    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(kind=kind), content, None)

    assert exc_info.value.failure == "parse_error"
    assert exc_info.value.response_bytes == len(content)


def test_validate_payload_rejects_invalid_utf8_html() -> None:
    content = b"<html>\xff</html>"

    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(kind="html"), content, "text/html")

    assert exc_info.value.failure == "parse_error"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3", id="pdf"),
        pytest.param(b"PK\x03\x04rest-of-zip", id="zip"),
        pytest.param(b"\x89PNG\r\n\x1a\n", id="png"),
        pytest.param(b"\xff\xd8\xff\xe0jpeg", id="jpeg"),
        pytest.param(b"\x1f\x8b\x08gzip", id="gzip"),
    ],
)
def test_validate_payload_rejects_binary_magic(content: bytes) -> None:
    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(), content, None)

    assert exc_info.value.failure == "parse_error"


def test_validate_payload_rejects_embedded_nul() -> None:
    content = b'{"value": "raw\x00byte"}'

    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(), content, "application/json")

    assert exc_info.value.failure == "parse_error"


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("image/png", id="image"),
        pytest.param("application/pdf", id="pdf"),
        pytest.param("application/zip", id="zip"),
        pytest.param("application/octet-stream", id="octet-stream"),
        pytest.param("application/gzip", id="gzip"),
    ],
)
def test_validate_payload_rejects_non_text_content_type(content_type: str) -> None:
    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(), b'{"items": []}', content_type)

    assert exc_info.value.failure == "transport_unavailable"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b" \n\t ", id="whitespace"),
    ],
)
def test_validate_payload_rejects_empty_body(content: bytes) -> None:
    with pytest.raises(PayloadRejected) as exc_info:
        validate_payload(make_profile(), content, "application/json")

    assert exc_info.value.failure == "parse_error"


def test_payload_rejection_carries_response_context() -> None:
    content = b"%PDF-1.7\nsecretpayload"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=content)

    with (
        transport_for(handler) as (transport, _, _),
        pytest.raises(PayloadRejected) as exc_info,
    ):
        transport.fetch(make_profile())

    error = exc_info.value
    assert error.failure == "parse_error"
    assert error.status_code == 200
    assert error.response_bytes == len(content)
    assert error.elapsed_seconds == pytest.approx(0.0)
    assert error.headers["content-type"] == "text/plain"
    assert "secretpayload" not in str(error)


# --- Lifecycle --------------------------------------------------------------


def test_close_is_idempotent_and_leaves_injected_client_open() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response()

    client = make_client(handler)
    try:
        transport = HttpTransport(make_settings(), client=client)
        transport.close()
        transport.close()
        assert client.is_closed is False
    finally:
        client.close()


def test_context_manager_does_not_close_injected_client() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response()

    client = make_client(handler)
    try:
        with HttpTransport(make_settings(), client=client) as transport:
            transport.fetch(make_profile())
        assert client.is_closed is False
    finally:
        client.close()

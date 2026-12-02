"""Offline orchestration tests for probe selection, persistence, and isolation."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar, cast

import httpx
import pytest

from source_canary.config import load_config
from source_canary.db import CanaryStore, ProbeRunInsert, StorageError
from source_canary.evaluator import SourceState
from source_canary.exit_codes import (
    EXIT_CONTRACT_ERROR,
    EXIT_DEGRADED,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from source_canary.http import HttpTransport
from source_canary.models import CanaryConfig
from source_canary.pipeline import (
    CheckBatchResult,
    CheckSourceResult,
    UnknownSourceError,
    run_check,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SOURCES = REPO_ROOT / "sources.toml"

EARLIER = "2026-01-01T00:00:00Z"
LATER = "2026-01-01T06:00:00Z"
CHECKED_AT = "2026-01-02T03:04:05Z"
REPORT_DATE = "2026-01-02"
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
FEDREG = "fedreg_documents"
DATAGOV = "datagov_datasets"
SEC = "sec_edgar_submissions"

Handler = Callable[[httpx.Request], httpx.Response]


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


@pytest.fixture(scope="module")
def config() -> CanaryConfig:
    return load_config(
        REPO_SOURCES,
        environ={},
        dotenv_path=FIXTURES / ".env-absent",
    )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[CanaryStore]:
    with CanaryStore.open(tmp_path / "canary.db") as opened:
        yield opened


def _payload(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _json_ok(
    fixture: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
) -> httpx.Response:
    headers = {"content-type": "application/json"}
    if etag is not None:
        headers["etag"] = etag
    if last_modified is not None:
        headers["last-modified"] = last_modified
    return httpx.Response(200, headers=headers, content=_payload(fixture))


def _html_ok(
    fixture: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
) -> httpx.Response:
    headers = {"content-type": "text/html; charset=utf-8"}
    if etag is not None:
        headers["etag"] = etag
    if last_modified is not None:
        headers["last-modified"] = last_modified
    return httpx.Response(200, headers=headers, content=_payload(fixture))


def _not_modified(*, etag: str | None = None, last_modified: str | None = None) -> httpx.Response:
    headers: dict[str, str] = {}
    if etag is not None:
        headers["etag"] = etag
    if last_modified is not None:
        headers["last-modified"] = last_modified
    return httpx.Response(304, headers=headers)


@contextmanager
def _transport_for(
    config: CanaryConfig,
    handler: Handler,
    *,
    environ: Mapping[str, str] | None = None,
) -> Generator[tuple[HttpTransport, FakeClock]]:
    clock = FakeClock()
    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )
    try:
        with HttpTransport(
            config.settings,
            client=client,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            environ={} if environ is None else environ,
        ) as transport:
            yield transport, clock
    finally:
        client.close()


def _single(result: CheckBatchResult) -> CheckSourceResult:
    assert len(result.results) == 1
    return result.results[0]


def _source(store: CanaryStore, slug: str):
    row = store.get_source(slug)
    assert row is not None
    return row


def _latest_run(store: CanaryStore, slug: str):
    row = store.get_latest_probe_run(slug)
    assert row is not None
    return row


def _events_for(store: CanaryStore, slug: str):
    return tuple(
        event for event in store.list_drift_events_for_date(REPORT_DATE) if event.slug == slug
    )


def _insert_run(
    store: CanaryStore,
    slug: str,
    *,
    status: SourceState = "healthy",
    checked_at: str = EARLIER,
    http_status: int | None = 200,
    etag: str | None = None,
    last_modified: str | None = None,
    matched_tier: int | None = 1,
    item_count: int = 20,
    field_coverage: Mapping[str, float] | None = None,
    skeleton_hash: str | None = "a" * 64,
    skeleton_paths: tuple[str, ...] = ("title:str",),
    error_message: str | None = None,
) -> int:
    return store.insert_probe_run(
        ProbeRunInsert(
            slug=slug,
            checked_at=checked_at,
            status=status,
            http_status=http_status,
            latency_ms=10,
            response_bytes=100,
            not_modified=False,
            etag=etag,
            last_modified=last_modified,
            matched_tier=matched_tier,
            item_count=item_count,
            field_coverage={} if field_coverage is None else field_coverage,
            skeleton_hash=skeleton_hash,
            skeleton_paths=skeleton_paths,
            error_message=error_message,
        )
    )


def _with_source_update(config: CanaryConfig, slug: str, **updates: object) -> CanaryConfig:
    profile = config.sources[slug].model_copy(update=updates)
    sources = dict(config.sources)
    sources[slug] = profile
    return config.model_copy(update={"sources": sources})


def test_initial_healthy_200_registers_source_run_and_baseline(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_ok(
            "fedreg_documents_healthy.json",
            etag='"fedreg-v1"',
            last_modified="Wed, 01 Jan 2026 00:00:00 GMT",
        )

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.checked_at == CHECKED_AT
    assert result.report_date == REPORT_DATE
    assert result.exit_code == EXIT_SUCCESS

    item = _single(result)
    assert item.slug == FEDREG
    assert item.status == "healthy"
    assert item.exit_code == EXIT_SUCCESS
    assert item.run_id == 1
    assert item.config_changed is False

    source = _source(store, FEDREG)
    assert source.last_status == "healthy"
    assert source.last_checked_at == CHECKED_AT
    assert source.baseline_run_id == 1

    run = _latest_run(store, FEDREG)
    assert run.http_status == 200
    assert run.not_modified is False
    assert run.response_bytes == len(_payload("fedreg_documents_healthy.json"))
    assert run.etag == '"fedreg-v1"'
    assert run.matched_tier == 1
    assert run.item_count == 20
    assert run.status == "healthy"
    assert _events_for(store, FEDREG) == ()
    assert "if-none-match" not in requests[0].headers


def test_second_200_with_etag_then_304_carries_metrics_forward(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []
    responses = iter(
        [
            _json_ok(
                "fedreg_documents_healthy.json",
                etag='"fedreg-v1"',
                last_modified="Wed, 01 Jan 2026 00:00:00 GMT",
            ),
            _not_modified(etag='"fedreg-v2"'),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        second = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    assert "if-none-match" not in requests[0].headers

    assert requests[1].headers["if-none-match"] == '"fedreg-v1"'
    assert requests[1].headers["if-modified-since"] == "Wed, 01 Jan 2026 00:00:00 GMT"

    item = _single(second)
    assert item.status == "healthy"
    assert item.exit_code == EXIT_SUCCESS
    assert item.run_id == 2

    first_run = store.get_probe_run(1)
    second_run = store.get_probe_run(2)
    assert first_run is not None
    assert second_run is not None
    assert second_run.http_status == 304
    assert second_run.response_bytes == 0
    assert second_run.not_modified is True
    assert second_run.etag == '"fedreg-v2"'
    assert second_run.last_modified == "Wed, 01 Jan 2026 00:00:00 GMT"
    assert second_run.matched_tier == first_run.matched_tier
    assert second_run.item_count == first_run.item_count
    assert second_run.field_coverage == first_run.field_coverage
    assert second_run.skeleton_hash == first_run.skeleton_hash
    assert second_run.skeleton_paths == first_run.skeleton_paths

    source = _source(store, FEDREG)
    assert source.baseline_run_id == 1
    assert source.last_status == "healthy"
    assert source.last_checked_at == CHECKED_AT


def test_changed_skeleton_rotates_baseline_and_logs_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"'),
            _json_ok("fedreg_documents_changed.json", etag='"fedreg-v2"'),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        second = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    item = _single(second)
    assert item.status == "changed"
    assert item.exit_code == EXIT_SUCCESS

    first_run = store.get_probe_run(1)
    second_run = store.get_probe_run(2)
    assert first_run is not None
    assert second_run is not None
    assert second_run.skeleton_hash != first_run.skeleton_hash

    source = _source(store, FEDREG)
    assert source.baseline_run_id == 2
    assert source.last_status == "changed"
    assert source.last_checked_at == CHECKED_AT

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "skeleton_changed"
    assert events[0].severity == "info"
    assert events[0].run_id == 2
    assert events[0].added_paths == ("fixture_extension:str",)


def test_304_after_changed_evaluates_healthy_without_duplicate_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"'),
            _json_ok("fedreg_documents_changed.json", etag='"fedreg-v2"'),
            _not_modified(etag='"fedreg-v2"'),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return next(responses)

    last_result: CheckBatchResult | None = None
    with _transport_for(config, handler) as (transport, _clock):
        for _ in range(3):
            last_result = run_check(
                config,
                store=store,
                transport=transport,
                selected_slugs=[FEDREG],
                now=FIXED_NOW,
            )

    assert last_result is not None
    item = _single(last_result)
    assert item.status == "healthy"
    assert item.exit_code == EXIT_SUCCESS
    assert item.run_id == 3

    third_run = store.get_probe_run(3)
    assert third_run is not None
    assert third_run.not_modified is True
    assert third_run.http_status == 304

    source = _source(store, FEDREG)
    assert source.baseline_run_id == 2
    assert len(_events_for(store, FEDREG)) == 1


def test_304_after_degraded_stays_degraded_with_one_warning_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    responses = iter(
        [
            _html_ok("datagov_datasets_healthy.html", etag='"datagov-v1"'),
            _html_ok("datagov_datasets_degraded_tier2.html", etag='"datagov-v2"'),
            _not_modified(etag='"datagov-v2"'),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[DATAGOV],
            now=FIXED_NOW,
        )
        second = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[DATAGOV],
            now=FIXED_NOW,
        )
        third = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[DATAGOV],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    assert _single(second).status == "degraded"
    assert _single(second).exit_code == EXIT_DEGRADED

    item = _single(third)
    assert item.status == "degraded"
    assert item.exit_code == EXIT_DEGRADED

    second_run = store.get_probe_run(2)
    third_run = store.get_probe_run(3)
    assert second_run is not None
    assert third_run is not None
    assert third_run.not_modified is True
    assert third_run.matched_tier == 2
    assert third_run.skeleton_hash == second_run.skeleton_hash

    source = _source(store, DATAGOV)
    assert source.baseline_run_id == 1
    assert source.last_status == "degraded"

    events = _events_for(store, DATAGOV)
    assert len(events) == 1
    assert events[0].drift_type == "tier_fallback"
    assert events[0].severity == "warning"


def test_config_change_clears_baseline_forces_unconditional_and_resets(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    updated_config = _with_source_update(config, FEDREG, max_items=60)
    requests: list[httpx.Request] = []
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"'),
            _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v2"'),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        second = run_check(
            updated_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    assert "if-none-match" not in requests[1].headers
    assert "if-modified-since" not in requests[1].headers

    item = _single(second)
    assert item.status == "healthy"
    assert item.exit_code == EXIT_SUCCESS
    assert item.config_changed is True
    assert item.run_id == 2

    source = _source(store, FEDREG)
    assert source.baseline_run_id == 2
    assert source.last_status == "healthy"
    assert source.config_hash == updated_config.sources[FEDREG].config_hash

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "config_changed"
    assert events[0].severity == "info"


def test_broken_fedreg_fixture_persists_run_and_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_ok("fedreg_documents_broken_schema.json", etag='"fedreg-v1"')

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_CONTRACT_ERROR
    item = _single(result)
    assert item.status == "broken"
    assert item.exit_code == EXIT_CONTRACT_ERROR
    assert item.run_id == 1
    assert item.error_message is not None
    assert "required field coverage below 1.0" in item.error_message

    run = _latest_run(store, FEDREG)
    assert run.status == "broken"
    assert run.http_status == 200
    assert run.error_message == item.error_message
    assert run.skeleton_hash is not None

    source = _source(store, FEDREG)
    assert source.last_status == "broken"
    assert source.baseline_run_id is None

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "schema_validation_failed"
    assert events[0].severity == "critical"
    assert events[0].current_status == "broken"


def test_transport_unavailable_persists_run_and_transport_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("connection failed", request=request)

    with _transport_for(config, handler) as (transport, clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_UNAVAILABLE
    item = _single(result)
    assert item.status == "unavailable"
    assert item.exit_code == EXIT_UNAVAILABLE
    assert item.run_id == 1
    assert item.error_message == "upstream request failed at the transport layer"
    assert len(requests) == 2
    assert clock.sleeps

    run = _latest_run(store, FEDREG)
    assert run.status == "unavailable"
    assert run.http_status is None
    assert run.response_bytes == 0
    assert run.not_modified is False
    assert run.field_coverage == {}
    assert run.skeleton_hash is None
    assert run.skeleton_paths == ()
    assert run.error_message == item.error_message

    source = _source(store, FEDREG)
    assert source.last_status == "unavailable"
    assert source.baseline_run_id is None

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "transport_unavailable"
    assert events[0].severity == "critical"


def test_payload_rejected_parse_error_is_broken(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    payload = b"payload-secret-marker not-json"
    etag = '"secret-etag-value"'

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "etag": etag},
            content=payload,
        )

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_CONTRACT_ERROR
    item = _single(result)
    assert item.status == "broken"
    assert item.exit_code == EXIT_CONTRACT_ERROR
    assert item.run_id == 1
    assert item.error_message is not None
    assert "JSON response does not start" in item.error_message
    assert "payload-secret-marker" not in item.error_message
    assert "secret-etag-value" not in item.error_message

    run = _latest_run(store, FEDREG)
    assert run.status == "broken"
    assert run.http_status == 200
    assert run.response_bytes == len(payload)
    assert run.matched_tier is None
    assert run.item_count == 0
    assert run.field_coverage == {}
    assert run.skeleton_hash is None
    assert run.skeleton_paths == ()
    assert run.etag == etag
    assert run.error_message == item.error_message

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "parse_error"
    assert events[0].severity == "critical"
    assert "payload-secret-marker" not in events[0].details
    assert "secret-etag-value" not in events[0].details


def test_payload_rejected_transport_unavailable_is_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    payload = b"%PDF-1.7 synthetic binary payload"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/pdf", "etag": '"binary-etag"'},
            content=payload,
        )

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_UNAVAILABLE
    item = _single(result)
    assert item.status == "unavailable"
    assert item.exit_code == EXIT_UNAVAILABLE
    assert item.run_id == 1
    assert item.error_message == "response Content-Type is not textual"

    run = _latest_run(store, FEDREG)
    assert run.http_status == 200
    assert run.response_bytes == len(payload)
    assert run.field_coverage == {}
    assert run.skeleton_hash is None
    assert run.skeleton_paths == ()
    assert run.etag == '"binary-etag"'

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "transport_unavailable"


def test_batch_precedence_broken_beats_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "catalog.data.gov":
            raise httpx.ConnectError("connection failed", request=request)
        return _json_ok("fedreg_documents_broken_schema.json")

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG, DATAGOV],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert [item.slug for item in result.results] == [DATAGOV, FEDREG]
    by_slug = {item.slug: item for item in result.results}
    assert by_slug[DATAGOV].status == "unavailable"
    assert by_slug[DATAGOV].exit_code == EXIT_UNAVAILABLE
    assert by_slug[FEDREG].status == "broken"
    assert by_slug[FEDREG].exit_code == EXIT_CONTRACT_ERROR

    assert _source(store, DATAGOV).last_status == "unavailable"
    assert _source(store, FEDREG).last_status == "broken"
    assert len(_events_for(store, DATAGOV)) == 1
    assert len(_events_for(store, FEDREG)) == 1


class _FailingStore(CanaryStore):
    """A store that rejects probe-run inserts for one slug."""

    fail_slug: ClassVar[str] = DATAGOV

    def insert_probe_run(self, run: ProbeRunInsert) -> int:
        if run.slug == self.fail_slug:
            raise StorageError("simulated storage failure")
        return super().insert_probe_run(run)


def test_storage_failure_is_isolated_and_other_sources_still_persist(
    config: CanaryConfig,
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "catalog.data.gov":
            return _html_ok("datagov_datasets_healthy.html", etag='"datagov-v1"')
        return _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"')

    with _FailingStore.open(tmp_path / "canary.db") as store:
        with _transport_for(config, handler) as (transport, _clock):
            result = run_check(
                config,
                store=store,
                transport=transport,
                selected_slugs=[FEDREG, DATAGOV],
                now=FIXED_NOW,
            )

        assert result.exit_code == EXIT_UNAVAILABLE
        by_slug = {item.slug: item for item in result.results}
        failed = by_slug[DATAGOV]
        assert failed.status == "unavailable"
        assert failed.exit_code == EXIT_UNAVAILABLE
        assert failed.run_id is None
        assert failed.error_message is not None

        healthy = by_slug[FEDREG]
        assert healthy.status == "healthy"
        assert healthy.run_id == 1

        assert store.get_latest_probe_run(DATAGOV) is None
        assert store.get_source(DATAGOV) is None
        assert _source(store, FEDREG).last_status == "healthy"
        assert _latest_run(store, FEDREG).status == "healthy"


def test_selected_subset_only_probes_and_exits_on_selected_source(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _html_ok("datagov_datasets_healthy.html", etag='"datagov-v1"')

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[DATAGOV],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_SUCCESS
    assert [item.slug for item in result.results] == [DATAGOV]
    assert len(requests) == 1
    assert store.get_source(FEDREG) is None


def test_unknown_selected_slug_raises_before_any_probe(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_ok("fedreg_documents_healthy.json")

    with (
        _transport_for(config, handler) as (transport, _clock),
        pytest.raises(UnknownSourceError, match="does-not-exist"),
    ):
        run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG, "does-not-exist"],
            now=FIXED_NOW,
        )

    assert requests == []
    assert store.get_source(FEDREG) is None


def test_all_enabled_sources_are_probed_when_selection_is_none(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    config_without_sec = _with_source_update(config, SEC, enabled=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "catalog.data.gov":
            return _html_ok("datagov_datasets_healthy.html", etag='"datagov-v1"')
        return _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"')

    with _transport_for(config_without_sec, handler) as (transport, _clock):
        result = run_check(
            config_without_sec,
            store=store,
            transport=transport,
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_SUCCESS
    assert [item.slug for item in result.results] == [DATAGOV, FEDREG]
    assert store.get_source(SEC) is None


def test_disabled_selected_sources_raise_usage_error(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    disabled = _with_source_update(config, FEDREG, enabled=False)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_ok("fedreg_documents_healthy.json")

    with (
        _transport_for(disabled, handler) as (transport, _clock),
        pytest.raises(UnknownSourceError, match="disabled"),
    ):
        run_check(
            disabled,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert requests == []
    assert store.get_source(FEDREG) is None


def test_two_identical_degraded_runs_insert_one_drift_event(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    responses = iter(
        [
            _html_ok("datagov_datasets_healthy.html", etag='"datagov-v1"'),
            _html_ok("datagov_datasets_degraded_tier2.html", etag='"datagov-v2"'),
            _html_ok("datagov_datasets_degraded_tier2.html", etag='"datagov-v2"'),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return next(responses)

    last_result: CheckBatchResult | None = None
    with _transport_for(config, handler) as (transport, _clock):
        for _ in range(3):
            last_result = run_check(
                config,
                store=store,
                transport=transport,
                selected_slugs=[DATAGOV],
                now=FIXED_NOW,
            )

    assert last_result is not None
    assert _single(last_result).status == "degraded"
    assert len(store.list_probe_runs_for_date(REPORT_DATE)) == 3
    events = _events_for(store, DATAGOV)
    assert len(events) == 1
    assert events[0].drift_type == "tier_fallback"


def test_first_run_without_baseline_sends_no_conditional_headers(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"')

    with _transport_for(config, handler) as (transport, _clock):
        run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert "if-none-match" not in requests[0].headers
    assert "if-modified-since" not in requests[0].headers


def test_broken_latest_run_disables_conditional_headers(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _json_ok("fedreg_documents_healthy.json", etag='"old-etag"')
        return _json_ok("fedreg_documents_healthy.json", etag='"fresh-etag"')

    with _transport_for(config, handler) as (transport, _clock):
        seeded = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        baseline_id = _single(seeded).run_id
        assert baseline_id is not None

        _insert_run(
            store,
            FEDREG,
            status="broken",
            checked_at=LATER,
            etag='"stale-etag"',
            matched_tier=None,
            item_count=0,
            field_coverage={},
            skeleton_hash=None,
            skeleton_paths=(),
            error_message="prior contract failure",
        )
        store.update_source_after_run(
            slug=FEDREG,
            status="broken",
            checked_at=LATER,
            baseline_run_id=baseline_id,
            updated_at=LATER,
        )

        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert "if-none-match" not in requests[1].headers
    assert "if-modified-since" not in requests[1].headers
    assert _single(result).status == "healthy"


def test_unavailable_latest_run_disables_conditional_headers(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _json_ok("fedreg_documents_healthy.json", etag='"old-etag"')
        return _json_ok("fedreg_documents_healthy.json", etag='"fresh-etag"')

    with _transport_for(config, handler) as (transport, _clock):
        seeded = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        baseline_id = _single(seeded).run_id
        assert baseline_id is not None

        _insert_run(
            store,
            FEDREG,
            status="unavailable",
            checked_at=LATER,
            http_status=None,
            etag='"stale-etag"',
            matched_tier=None,
            item_count=0,
            field_coverage={},
            skeleton_hash=None,
            skeleton_paths=(),
            error_message="prior transport failure",
        )
        store.update_source_after_run(
            slug=FEDREG,
            status="unavailable",
            checked_at=LATER,
            baseline_run_id=baseline_id,
            updated_at=LATER,
        )

        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert "if-none-match" not in requests[1].headers
    assert "if-modified-since" not in requests[1].headers
    assert _single(result).status == "healthy"


def test_latest_run_without_validators_disables_conditional_headers(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _json_ok("fedreg_documents_healthy.json")
        return _json_ok("fedreg_documents_healthy.json", etag='"fresh-etag"')

    with _transport_for(config, handler) as (transport, _clock):
        seeded = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    seeded_run = _single(seeded)
    assert seeded_run.run_id is not None
    assert "if-none-match" not in requests[1].headers
    assert "if-modified-since" not in requests[1].headers
    assert _single(result).status == "healthy"
    assert _source(store, FEDREG).baseline_run_id == seeded_run.run_id


def test_304_without_previous_run_is_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _not_modified(etag='"orphan-etag"')

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_UNAVAILABLE
    item = _single(result)
    assert item.status == "unavailable"
    assert item.run_id == 1
    assert item.error_message is not None
    assert "304" in item.error_message
    assert "if-none-match" not in requests[0].headers

    run = _latest_run(store, FEDREG)
    assert run.http_status == 304
    assert run.not_modified is True
    assert run.response_bytes == 0
    assert run.field_coverage == {}
    assert run.skeleton_hash is None
    assert run.status == "unavailable"
    assert run.etag == '"orphan-etag"'

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "transport_unavailable"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                datetime(2026, 1, 2, 5, 4, 5, tzinfo=timezone(timedelta(hours=2))),
                "2026-01-02T03:04:05Z",
                "2026-01-02",
            ),
            id="positive-offset",
        ),
        pytest.param(
            (
                datetime.fromisoformat("2026-01-02T03:04:05"),
                "2026-01-02T03:04:05Z",
                "2026-01-02",
            ),
            id="naive",
        ),
        pytest.param(
            (
                datetime(2026, 1, 1, 23, 30, 0, tzinfo=timezone(timedelta(hours=-2))),
                "2026-01-02T01:30:00Z",
                "2026-01-02",
            ),
            id="negative-offset",
        ),
    ],
)
def test_injected_now_is_normalized_to_utc(
    config: CanaryConfig,
    store: CanaryStore,
    case: tuple[datetime, str, str],
) -> None:
    now, expected_checked_at, expected_report_date = case

    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_ok("fedreg_documents_healthy.json")

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=now,
        )

    assert result.checked_at == expected_checked_at
    assert result.report_date == expected_report_date
    run = _latest_run(store, FEDREG)
    assert run.checked_at == expected_checked_at
    assert _source(store, FEDREG).last_checked_at == expected_checked_at


def test_broken_error_messages_do_not_leak_payload_or_header_values(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    etag = '"sensitive-fixture-etag"'

    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_ok("fedreg_documents_broken_schema.json", etag=etag)

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    item = _single(result)
    assert item.error_message is not None
    assert "Synthetic" not in item.error_message
    assert "sensitive-fixture-etag" not in item.error_message

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert "Synthetic" not in events[0].details
    assert "sensitive-fixture-etag" not in events[0].details


# ---------------------------------------------------------------------------
# Audit regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            cast(
                "tuple[dict[str, object], dict[str, object]]",
                (
                    {"items_mode": "columnar"},
                    {"results": {"first": ["a", "b"], "second": ["a"]}},
                ),
            ),
            id="ragged-columnar",
        ),
        pytest.param(
            cast(
                "tuple[dict[str, object], dict[str, object]]",
                ({}, {"results": [1, 2]}),
            ),
            id="non-dict-items",
        ),
        pytest.param(
            cast(
                "tuple[dict[str, object], dict[str, object]]",
                ({}, {"results": {"unexpected": "mapping"}}),
            ),
            id="non-list-container",
        ),
    ],
)
def test_unusable_json_shapes_are_schema_validation_failed_not_cardinality(
    config: CanaryConfig,
    store: CanaryStore,
    case: tuple[dict[str, object], dict[str, object]],
) -> None:
    updates, payload = case
    profile_config = _with_source_update(config, FEDREG, **updates)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=json.dumps(payload).encode("utf-8"),
        )

    with _transport_for(profile_config, handler) as (transport, _clock):
        result = run_check(
            profile_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_CONTRACT_ERROR
    item = _single(result)
    assert item.status == "broken"
    assert item.exit_code == EXIT_CONTRACT_ERROR
    assert item.run_id == 1

    run = _latest_run(store, FEDREG)
    assert run.status == "broken"
    assert run.error_message is not None
    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "schema_validation_failed"
    assert events[0].current_status == "broken"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("broken", 200), id="broken"),
        pytest.param(("unavailable", None), id="unavailable"),
    ],
)
def test_unsolicited_304_after_broken_or_unavailable_is_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
    case: tuple[SourceState, int | None],
) -> None:
    prior_status, prior_http_status = case
    requests: list[httpx.Request] = []
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json", etag='"healthy-etag"'),
            _not_modified(etag='"stale-etag"'),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        baseline_id = _single(first).run_id
        assert baseline_id is not None

        _insert_run(
            store,
            FEDREG,
            status=prior_status,
            checked_at=LATER,
            http_status=prior_http_status,
            etag='"stale-etag"',
            matched_tier=None,
            item_count=0,
            field_coverage={},
            skeleton_hash=None,
            skeleton_paths=(),
            error_message=f"prior {prior_status} run",
        )
        store.update_source_after_run(
            slug=FEDREG,
            status=prior_status,
            checked_at=LATER,
            baseline_run_id=baseline_id,
            updated_at=LATER,
        )

        second = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert "if-none-match" not in requests[1].headers
    assert "if-modified-since" not in requests[1].headers
    assert second.exit_code == EXIT_UNAVAILABLE
    item = _single(second)
    assert item.status == "unavailable"
    assert item.exit_code == EXIT_UNAVAILABLE
    assert item.run_id == 3
    assert item.error_message is not None
    assert "304" in item.error_message

    run = _latest_run(store, FEDREG)
    assert run.status == "unavailable"
    assert run.http_status == 304
    assert run.item_count == 0
    assert run.field_coverage == {}
    assert run.skeleton_hash is None
    assert run.skeleton_paths == ()

    source = _source(store, FEDREG)
    assert source.last_status == "unavailable"
    assert source.baseline_run_id == 1
    assert [event.drift_type for event in _events_for(store, FEDREG)] == ["transport_unavailable"]


def test_unsolicited_304_after_config_change_is_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    updated_config = _with_source_update(config, FEDREG, max_items=60)
    requests: list[httpx.Request] = []
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"'),
            _not_modified(etag='"stale-etag"'),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return next(responses)

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        second = run_check(
            updated_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    assert "if-none-match" not in requests[1].headers
    assert second.exit_code == EXIT_UNAVAILABLE
    item = _single(second)
    assert item.status == "unavailable"
    assert item.config_changed is True
    assert item.run_id == 2

    run = _latest_run(store, FEDREG)
    assert run.status == "unavailable"
    assert run.http_status == 304
    assert run.item_count == 0
    assert run.field_coverage == {}
    assert run.skeleton_hash is None

    source = _source(store, FEDREG)
    assert source.last_status == "unavailable"
    assert source.baseline_run_id is None
    assert source.config_hash == updated_config.sources[FEDREG].config_hash
    assert [event.drift_type for event in _events_for(store, FEDREG)] == [
        "config_changed",
        "transport_unavailable",
    ]


def test_interrupted_config_change_probe_keeps_old_hash_for_next_run(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    updated_config = _with_source_update(config, FEDREG, max_items=60)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v1"')
        if len(requests) == 2:
            raise RuntimeError("simulated interruption")
        return _json_ok("fedreg_documents_healthy.json", etag='"fedreg-v2"')

    with _transport_for(config, handler) as (transport, _clock):
        first = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        interrupted = run_check(
            updated_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )
        interrupted_hash = _source(store, FEDREG).config_hash
        recovered = run_check(
            updated_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert first.exit_code == EXIT_SUCCESS
    assert interrupted.exit_code == EXIT_UNAVAILABLE
    assert _single(interrupted).run_id is None
    assert interrupted_hash == config.sources[FEDREG].config_hash

    assert recovered.exit_code == EXIT_SUCCESS
    recovered_item = _single(recovered)
    assert recovered_item.status == "healthy"
    assert recovered_item.config_changed is True
    assert recovered_item.run_id == 2
    assert [event.drift_type for event in _events_for(store, FEDREG)] == ["config_changed"]


def test_dotenv_example_placeholder_header_is_unavailable(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    placeholder = "SampleCompanyName AdminContact@<sample company domain>.com"
    placeholder_config = _with_source_update(
        config,
        FEDREG,
        headers={"User-Agent": "${SEC_USER_AGENT}"},
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_ok("fedreg_documents_healthy.json")

    with _transport_for(
        placeholder_config,
        handler,
        environ={"SEC_USER_AGENT": placeholder},
    ) as (transport, _clock):
        result = run_check(
            placeholder_config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert requests == []
    assert result.exit_code == EXIT_UNAVAILABLE
    item = _single(result)
    assert item.status == "unavailable"
    assert item.exit_code == EXIT_UNAVAILABLE
    assert item.run_id == 1
    assert item.error_message is not None
    assert "SEC_USER_AGENT" in item.error_message

    run = _latest_run(store, FEDREG)
    assert run.status == "unavailable"
    assert run.http_status is None
    assert run.error_message == item.error_message


def test_deeply_nested_json_is_broken_with_a_persisted_run(
    config: CanaryConfig,
    store: CanaryStore,
) -> None:
    # Deep enough to exceed the JSON parser's nesting guard on every supported
    # interpreter: 3.14 raised its C-stack limit well beyond 10_000 levels.
    payload = (b"[" * 1_000_000) + b"0" + (b"]" * 1_000_000)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=payload,
        )

    with _transport_for(config, handler) as (transport, _clock):
        result = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=[FEDREG],
            now=FIXED_NOW,
        )

    assert result.exit_code == EXIT_CONTRACT_ERROR
    item = _single(result)
    assert item.status == "broken"
    assert item.exit_code == EXIT_CONTRACT_ERROR
    assert item.run_id == 1
    assert item.error_message is not None

    run = _latest_run(store, FEDREG)
    assert run.run_id == 1
    assert run.status == "broken"
    assert run.http_status == 200
    assert run.error_message == item.error_message

    events = _events_for(store, FEDREG)
    assert len(events) == 1
    assert events[0].drift_type == "parse_error"

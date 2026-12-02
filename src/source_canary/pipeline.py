"""Internal probe orchestration: selection, transport, evaluation, and persistence.

The pipeline is deliberately transport- and store-agnostic at its boundary.  It
never performs network I/O inside a database transaction, isolates each source
behind its own exception boundary, and always persists the run row before the
drift events that reference it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from source_canary.db import (
    CanaryStore,
    DriftEventInsert,
    ProbeRunInsert,
    ProbeRunRow,
)
from source_canary.evaluator import (
    EvaluationResult,
    RunMetrics,
    SourceState,
    evaluate_extracted,
    evaluate_unavailable,
    metrics_from_extraction,
)
from source_canary.exit_codes import EXIT_UNAVAILABLE, resolve_batch_exit
from source_canary.extract import ExtractionResult, extract_html, extract_json
from source_canary.http import (
    HttpResponse,
    HttpTransport,
    PayloadRejected,
    TransportUnavailable,
)
from source_canary.models import CanaryConfig, SourceProfile

_CONDITIONAL_STATUSES = frozenset({"healthy", "changed", "degraded"})
_NOT_MODIFIED_STATUS = 304


class UnknownSourceError(ValueError):
    """Raised when a selected slug is not declared in the configuration."""


@dataclass(frozen=True, slots=True)
class CheckSourceResult:
    """The outcome of one source probe within a batch."""

    slug: str
    status: SourceState
    exit_code: int
    run_id: int | None
    error_message: str | None
    config_changed: bool


@dataclass(frozen=True, slots=True)
class CheckBatchResult:
    """The ordered outcomes of one ``check`` invocation."""

    results: tuple[CheckSourceResult, ...]
    exit_code: int
    report_date: str
    checked_at: str


@dataclass(frozen=True, slots=True)
class _ProbeContext:
    """Per-source state read once, before the transport call."""

    existing_baseline: RunMetrics | None
    previous_latest: ProbeRunRow | None
    previous_status: SourceState | None
    config_changed: bool
    evaluation_baseline: RunMetrics | None
    conditional_headers: Mapping[str, str]


def run_check(
    config: CanaryConfig,
    *,
    store: CanaryStore,
    transport: HttpTransport,
    selected_slugs: Sequence[str] | None = None,
    strict: bool = False,
    now: datetime | None = None,
) -> CheckBatchResult:
    """Probe selected sources, persist each outcome, and resolve the batch exit."""
    checked_at = _format_utc(now)
    report_date = checked_at[:10]
    slugs = _select_slugs(config, selected_slugs)

    results: list[CheckSourceResult] = []
    for slug in slugs:
        profile = config.sources[slug]
        try:
            result = _probe_source(
                slug,
                profile,
                store=store,
                transport=transport,
                strict=strict,
                checked_at=checked_at,
            )
        except Exception as exc:  # noqa: BLE001 - isolate unexpected per-source failures
            result = CheckSourceResult(
                slug=slug,
                status="unavailable",
                exit_code=EXIT_UNAVAILABLE,
                run_id=None,
                error_message=_unexpected_error_message(exc),
                config_changed=False,
            )
        results.append(result)

    return CheckBatchResult(
        results=tuple(results),
        exit_code=resolve_batch_exit(result.exit_code for result in results),
        report_date=report_date,
        checked_at=checked_at,
    )


def _select_slugs(
    config: CanaryConfig,
    selected_slugs: Sequence[str] | None,
) -> tuple[str, ...]:
    if selected_slugs is None:
        return tuple(sorted(slug for slug, profile in config.sources.items() if profile.enabled))

    unknown = sorted({slug for slug in selected_slugs if slug not in config.sources})
    if unknown:
        raise UnknownSourceError("unknown source slug(s): " + ", ".join(unknown))

    disabled = sorted({slug for slug in selected_slugs if not config.sources[slug].enabled})
    if disabled:
        raise UnknownSourceError("disabled source slug(s): " + ", ".join(disabled))

    return tuple(sorted(set(selected_slugs)))


def _load_probe_context(
    store: CanaryStore,
    slug: str,
    profile: SourceProfile,
) -> _ProbeContext:
    existing_source = store.get_source(slug)
    baseline_run_id = None if existing_source is None else existing_source.baseline_run_id
    existing_baseline = _load_metrics(store, baseline_run_id)
    previous_latest = store.get_latest_probe_run(slug)
    config_changed = (
        existing_source is not None and existing_source.config_hash != profile.config_hash
    )
    return _ProbeContext(
        existing_baseline=existing_baseline,
        previous_latest=previous_latest,
        previous_status=None if previous_latest is None else previous_latest.status,
        config_changed=config_changed,
        evaluation_baseline=None if config_changed else existing_baseline,
        conditional_headers=_conditional_headers(
            baseline_run_id=baseline_run_id,
            previous_latest=previous_latest,
            config_changed=config_changed,
        ),
    )


def _probe_source(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    transport: HttpTransport,
    strict: bool,
    checked_at: str,
) -> CheckSourceResult:
    context = _load_probe_context(store, slug, profile)

    try:
        response = transport.fetch(profile, conditional_headers=context.conditional_headers)
    except PayloadRejected as exc:
        return _persist_payload_rejected(
            slug,
            profile,
            store=store,
            context=context,
            strict=strict,
            checked_at=checked_at,
            exc=exc,
        )
    except TransportUnavailable as exc:
        return _persist_transport_unavailable(
            slug,
            profile,
            store=store,
            context=context,
            checked_at=checked_at,
            exc=exc,
        )

    if response.status_code == _NOT_MODIFIED_STATUS:
        return _handle_not_modified(
            slug,
            profile,
            store=store,
            response=response,
            context=context,
            strict=strict,
            checked_at=checked_at,
        )

    return _handle_ok(
        slug,
        profile,
        store=store,
        response=response,
        context=context,
        strict=strict,
        checked_at=checked_at,
    )


def _probe_run(
    slug: str,
    checked_at: str,
    *,
    status: SourceState,
    http_status: int | None,
    elapsed_seconds: float,
    response_bytes: int,
    not_modified: bool,
    etag: str | None,
    last_modified: str | None,
    metrics: RunMetrics | None,
    error_message: str | None,
) -> ProbeRunInsert:
    """Build one probe-run row from transport fields and optional metrics."""
    return ProbeRunInsert(
        slug=slug,
        checked_at=checked_at,
        status=status,
        http_status=http_status,
        latency_ms=_latency_ms(elapsed_seconds),
        response_bytes=response_bytes,
        not_modified=not_modified,
        etag=etag,
        last_modified=last_modified,
        matched_tier=_matched_tier(metrics),
        item_count=0 if metrics is None else metrics.item_count,
        field_coverage={} if metrics is None else metrics.field_coverage,
        skeleton_hash=_skeleton_hash(metrics),
        skeleton_paths=() if metrics is None else metrics.skeleton_paths,
        error_message=error_message,
    )


def _handle_ok(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    response: HttpResponse,
    context: _ProbeContext,
    strict: bool,
    checked_at: str,
) -> CheckSourceResult:
    extraction = _extract(profile, response.content)
    metrics = metrics_from_extraction(extraction)
    evaluation = evaluate_extracted(
        profile,
        metrics,
        baseline=context.evaluation_baseline,
        previous_status=context.previous_status,
        strict=strict,
        config_changed=context.config_changed,
    )
    run = _probe_run(
        slug,
        checked_at,
        status=evaluation.status,
        http_status=response.status_code,
        elapsed_seconds=response.elapsed_seconds,
        response_bytes=len(response.content),
        not_modified=False,
        etag=response.etag,
        last_modified=response.last_modified,
        metrics=metrics,
        error_message=_run_error_message(metrics, evaluation),
    )
    return _persist_outcome(
        slug,
        profile,
        store=store,
        context=context,
        metrics=metrics,
        evaluation=evaluation,
        run=run,
    )


def _handle_not_modified(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    response: HttpResponse,
    context: _ProbeContext,
    strict: bool,
    checked_at: str,
) -> CheckSourceResult:
    previous_latest = context.previous_latest
    if not context.conditional_headers or previous_latest is None:
        return _persist_invalid_not_modified(
            slug,
            profile,
            store=store,
            response=response,
            context=context,
            checked_at=checked_at,
        )
    return _persist_carried_not_modified(
        slug,
        profile,
        store=store,
        response=response,
        context=context,
        previous_latest=previous_latest,
        strict=strict,
        checked_at=checked_at,
    )


def _persist_invalid_not_modified(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    response: HttpResponse,
    context: _ProbeContext,
    checked_at: str,
) -> CheckSourceResult:
    message = "upstream returned HTTP 304 without a conditional request"
    evaluation = evaluate_unavailable(
        error_message=message,
        baseline=context.evaluation_baseline,
        config_changed=context.config_changed,
    )
    run = _probe_run(
        slug,
        checked_at,
        status=evaluation.status,
        http_status=response.status_code,
        elapsed_seconds=response.elapsed_seconds,
        response_bytes=0,
        not_modified=True,
        etag=response.etag,
        last_modified=response.last_modified,
        metrics=None,
        error_message=message,
    )
    return _persist_outcome(
        slug,
        profile,
        store=store,
        context=context,
        metrics=None,
        evaluation=evaluation,
        run=run,
    )


def _persist_carried_not_modified(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    response: HttpResponse,
    context: _ProbeContext,
    previous_latest: ProbeRunRow,
    strict: bool,
    checked_at: str,
) -> CheckSourceResult:
    carried = _carried_metrics(previous_latest)
    evaluation = evaluate_extracted(
        profile,
        carried,
        baseline=context.evaluation_baseline,
        previous_status=context.previous_status,
        strict=strict,
        config_changed=context.config_changed,
    )
    run = _probe_run(
        slug,
        checked_at,
        status=evaluation.status,
        http_status=response.status_code,
        elapsed_seconds=response.elapsed_seconds,
        response_bytes=0,
        not_modified=True,
        etag=response.etag or previous_latest.etag,
        last_modified=response.last_modified or previous_latest.last_modified,
        metrics=carried,
        error_message=_run_error_message(carried, evaluation),
    )
    return _persist_outcome(
        slug,
        profile,
        store=store,
        context=context,
        metrics=carried,
        evaluation=evaluation,
        run=run,
    )


def _persist_payload_rejected(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    context: _ProbeContext,
    strict: bool,
    checked_at: str,
    exc: PayloadRejected,
) -> CheckSourceResult:
    if exc.failure == "parse_error":
        metrics: RunMetrics | None = _parse_failure_metrics(str(exc))
        evaluation = evaluate_extracted(
            profile,
            metrics,
            baseline=context.evaluation_baseline,
            previous_status=context.previous_status,
            strict=strict,
            config_changed=context.config_changed,
        )
        error_message = _run_error_message(metrics, evaluation)
    else:
        metrics = None
        evaluation = evaluate_unavailable(
            error_message=str(exc),
            baseline=context.evaluation_baseline,
            config_changed=context.config_changed,
        )
        error_message = str(exc)

    run = _probe_run(
        slug,
        checked_at,
        status=evaluation.status,
        http_status=exc.status_code,
        elapsed_seconds=exc.elapsed_seconds,
        response_bytes=max(0, exc.response_bytes),
        not_modified=False,
        etag=exc.headers.get("etag"),
        last_modified=exc.headers.get("last-modified"),
        metrics=metrics,
        error_message=error_message,
    )
    return _persist_outcome(
        slug,
        profile,
        store=store,
        context=context,
        metrics=metrics,
        evaluation=evaluation,
        run=run,
    )


def _parse_failure_metrics(message: str) -> RunMetrics:
    return RunMetrics(
        matched_tier=None,
        item_count=0,
        field_coverage={},
        skeleton_hash=None,
        skeleton_paths=(),
        failure="parse_error",
        error_message=message,
    )


def _persist_transport_unavailable(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    context: _ProbeContext,
    checked_at: str,
    exc: TransportUnavailable,
) -> CheckSourceResult:
    message = str(exc)
    evaluation = evaluate_unavailable(
        error_message=message,
        baseline=context.evaluation_baseline,
        config_changed=context.config_changed,
    )
    run = _probe_run(
        slug,
        checked_at,
        status=evaluation.status,
        http_status=exc.status_code,
        elapsed_seconds=exc.elapsed_seconds,
        response_bytes=max(0, exc.response_bytes),
        not_modified=False,
        etag=exc.headers.get("etag"),
        last_modified=exc.headers.get("last-modified"),
        metrics=None,
        error_message=message,
    )
    return _persist_outcome(
        slug,
        profile,
        store=store,
        context=context,
        metrics=None,
        evaluation=evaluation,
        run=run,
    )


def _persist_outcome(
    slug: str,
    profile: SourceProfile,
    *,
    store: CanaryStore,
    context: _ProbeContext,
    metrics: RunMetrics | None,
    evaluation: EvaluationResult,
    run: ProbeRunInsert,
) -> CheckSourceResult:
    try:
        with store.transaction():
            registration = store.register_source(slug, profile, now=run.checked_at)
            run_id = store.insert_probe_run(run)
            baseline_run_id = (
                run_id
                if evaluation.baseline_action == "set_current"
                else registration.source.baseline_run_id
            )
            store.update_source_after_run(
                slug=slug,
                status=evaluation.status,
                checked_at=run.checked_at,
                baseline_run_id=baseline_run_id,
                updated_at=run.checked_at,
            )
            _insert_drift_events(
                store,
                slug=slug,
                run=run,
                run_id=run_id,
                metrics=metrics,
                evaluation=evaluation,
                context=context,
            )
    except Exception as exc:  # noqa: BLE001 - report persistence failures as unavailable
        return CheckSourceResult(
            slug=slug,
            status="unavailable",
            exit_code=EXIT_UNAVAILABLE,
            run_id=None,
            error_message=_storage_error_message(exc),
            config_changed=context.config_changed,
        )

    return CheckSourceResult(
        slug=slug,
        status=evaluation.status,
        exit_code=evaluation.exit_code,
        run_id=run_id,
        error_message=run.error_message,
        config_changed=context.config_changed,
    )


def _insert_drift_events(
    store: CanaryStore,
    *,
    slug: str,
    run: ProbeRunInsert,
    run_id: int,
    metrics: RunMetrics | None,
    evaluation: EvaluationResult,
    context: _ProbeContext,
) -> None:
    for plan in evaluation.events:
        store.insert_drift_event(
            DriftEventInsert(
                run_id=run_id,
                slug=slug,
                detected_at=run.checked_at,
                severity=plan.severity,
                drift_type=plan.drift_type,
                previous_status=context.previous_status,
                current_status=evaluation.status,
                previous_skeleton_hash=_skeleton_hash(context.existing_baseline),
                current_skeleton_hash=_skeleton_hash(metrics),
                previous_tier=_matched_tier(context.existing_baseline),
                current_tier=_matched_tier(metrics),
                added_paths=plan.added_paths,
                removed_paths=plan.removed_paths,
                details=plan.details,
            )
        )


def _conditional_headers(
    baseline_run_id: int | None,
    previous_latest: ProbeRunRow | None,
    *,
    config_changed: bool,
) -> dict[str, str]:
    if config_changed:
        return {}
    if baseline_run_id is None:
        return {}
    if previous_latest is None or previous_latest.status not in _CONDITIONAL_STATUSES:
        return {}

    headers: dict[str, str] = {}
    if previous_latest.etag is not None:
        headers["If-None-Match"] = previous_latest.etag
    if previous_latest.last_modified is not None:
        headers["If-Modified-Since"] = previous_latest.last_modified
    return headers


def _extract(profile: SourceProfile, content: bytes) -> ExtractionResult:
    if profile.kind == "json":
        return extract_json(content, profile)
    return extract_html(content, profile)


def _load_metrics(store: CanaryStore, run_id: int | None) -> RunMetrics | None:
    if run_id is None:
        return None
    row = store.get_probe_run(run_id)
    return None if row is None else _metrics_from_run_row(row)


def _metrics_from_run_row(row: ProbeRunRow) -> RunMetrics:
    return RunMetrics(
        matched_tier=row.matched_tier,
        item_count=row.item_count,
        field_coverage=dict(row.field_coverage),
        skeleton_hash=row.skeleton_hash,
        skeleton_paths=row.skeleton_paths,
        failure=None,
        error_message=None,
    )


def _carried_metrics(previous: ProbeRunRow) -> RunMetrics:
    return RunMetrics(
        matched_tier=previous.matched_tier,
        item_count=previous.item_count,
        field_coverage=dict(previous.field_coverage),
        skeleton_hash=previous.skeleton_hash,
        skeleton_paths=previous.skeleton_paths,
        failure=None,
        error_message=None,
    )


def _run_error_message(metrics: RunMetrics, evaluation: EvaluationResult) -> str | None:
    if metrics.error_message is not None:
        return metrics.error_message
    if evaluation.status != "broken":
        return None
    for plan in reversed(evaluation.events):
        if plan.severity == "critical":
            return plan.details
    return None


def _skeleton_hash(metrics: RunMetrics | None) -> str | None:
    return None if metrics is None else metrics.skeleton_hash


def _matched_tier(metrics: RunMetrics | None) -> int | None:
    return None if metrics is None else metrics.matched_tier


def _latency_ms(elapsed_seconds: float) -> int:
    return max(0, round(elapsed_seconds * 1000))


def _format_utc(now: datetime | None) -> str:
    moment = datetime.now(UTC) if now is None else now
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=UTC)
    else:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _unexpected_error_message(exc: Exception) -> str:
    return f"probe failed before persistence: {type(exc).__name__}"


def _storage_error_message(exc: Exception) -> str:
    return f"storage failure while persisting probe result: {type(exc).__name__}"


__all__ = [
    "CheckBatchResult",
    "CheckSourceResult",
    "UnknownSourceError",
    "run_check",
]

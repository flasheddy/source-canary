"""Pure unified five-state evaluation for extracted source metrics."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from source_canary.exit_codes import (
    EXIT_CONTRACT_ERROR,
    EXIT_DEGRADED,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from source_canary.extract import ExtractionResult
from source_canary.models import SourceProfile

type SourceState = Literal["healthy", "changed", "degraded", "broken", "unavailable"]
type Severity = Literal["info", "warning", "critical"]
type DriftType = Literal[
    "config_changed",
    "skeleton_changed",
    "tier_fallback",
    "cardinality_warning",
    "optional_field_drop",
    "no_tier_match",
    "cardinality_out_of_bounds",
    "schema_validation_failed",
    "parse_error",
    "transport_unavailable",
]
type _BaselineAction = Literal["set_current", "preserve"]


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """Metrics for one probe run, independent of HTTP or storage details."""

    run_id: int
    matched_tier: int | None
    item_count: int
    field_coverage: Mapping[str, float]
    skeleton_hash: str | None
    skeleton_paths: tuple[str, ...]
    failure: Literal["parse_error", "no_tier_match", "schema_validation_failed"] | None
    error_message: str | None


@dataclass(frozen=True, slots=True)
class DriftEventPlan:
    """A drift event that the persistence layer may insert after deduplication."""

    drift_type: DriftType
    severity: Severity
    details: str
    added_paths: tuple[str, ...] = ()
    removed_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """The classified state plus the events and baseline action to persist."""

    status: SourceState
    exit_code: int
    events: tuple[DriftEventPlan, ...]
    baseline_action: _BaselineAction
    baseline_run_id: int | None


def metrics_from_extraction(result: ExtractionResult, *, run_id: int) -> RunMetrics:
    """Snapshot an extraction result under a probe run identifier."""
    return RunMetrics(
        run_id=run_id,
        matched_tier=result.matched_tier,
        item_count=result.item_count,
        field_coverage=dict(result.field_coverage),
        skeleton_hash=result.skeleton_hash,
        skeleton_paths=result.skeleton_paths,
        failure=result.failure,
        error_message=result.error_message,
    )


def evaluate_extracted(
    profile: SourceProfile,
    current: RunMetrics,
    *,
    baseline: RunMetrics | None,
    previous_status: SourceState | None,
    strict: bool = False,
    config_changed: bool = False,
) -> EvaluationResult:
    """Classify one extracted run, including simulated ``304`` evaluations."""
    events: list[DriftEventPlan] = []
    if config_changed:
        events.append(_config_changed_event())

    active_baseline = None if config_changed else baseline

    broken = _broken_event(profile, current, active_baseline)
    if broken is not None:
        events.append(broken)
        return EvaluationResult(
            status="broken",
            exit_code=EXIT_CONTRACT_ERROR,
            events=tuple(events),
            baseline_action="preserve",
            baseline_run_id=None if config_changed else _baseline_id(baseline),
        )

    degradation = _degradation_event(profile, current, active_baseline)
    if degradation is not None:
        events.append(degradation)
        baseline_action: _BaselineAction
        baseline_run_id: int | None
        if active_baseline is None:
            baseline_action = "set_current"
            baseline_run_id = current.run_id
        else:
            baseline_action = "preserve"
            baseline_run_id = active_baseline.run_id
        return EvaluationResult(
            status="degraded",
            exit_code=EXIT_DEGRADED,
            events=tuple(events),
            baseline_action=baseline_action,
            baseline_run_id=baseline_run_id,
        )

    if (
        active_baseline is not None
        and current.matched_tier == 1
        and profile.warn_low_items <= current.item_count <= profile.max_items
        and active_baseline.skeleton_hash != current.skeleton_hash
    ):
        events.append(_skeleton_changed_event(active_baseline, current))
        return EvaluationResult(
            status="changed",
            exit_code=EXIT_DEGRADED if strict else EXIT_SUCCESS,
            events=tuple(events),
            baseline_action="set_current",
            baseline_run_id=current.run_id,
        )

    if (
        active_baseline is None
        or previous_status in {"degraded", "broken", "unavailable"}
        or config_changed
    ):
        return EvaluationResult(
            status="healthy",
            exit_code=EXIT_SUCCESS,
            events=tuple(events),
            baseline_action="set_current",
            baseline_run_id=current.run_id,
        )

    return EvaluationResult(
        status="healthy",
        exit_code=EXIT_SUCCESS,
        events=tuple(events),
        baseline_action="preserve",
        baseline_run_id=active_baseline.run_id,
    )


def evaluate_unavailable(
    *,
    error_message: str,
    baseline: RunMetrics | None = None,
    config_changed: bool = False,
) -> EvaluationResult:
    """Classify a transport failure that happened before contract evaluation.

    ``error_message`` is expected to be a diagnostic already sanitized by the
    transport boundary; raw response bodies and header values must never be
    passed here.
    """
    events: list[DriftEventPlan] = []
    if config_changed:
        events.append(_config_changed_event())

    message = error_message.strip() or "probe failed before contract evaluation"
    events.append(
        DriftEventPlan(
            drift_type="transport_unavailable",
            severity="critical",
            details=f"transport_unavailable: {message}",
        )
    )

    active_baseline = None if config_changed else baseline
    return EvaluationResult(
        status="unavailable",
        exit_code=EXIT_UNAVAILABLE,
        events=tuple(events),
        baseline_action="preserve",
        baseline_run_id=_baseline_id(active_baseline),
    )


def _broken_event(
    profile: SourceProfile,
    current: RunMetrics,
    baseline: RunMetrics | None,
) -> DriftEventPlan | None:
    if current.failure == "parse_error":
        message = current.error_message or "payload could not be parsed"
        return _state_event(
            "parse_error",
            "critical",
            f"parse_error: {message}",
            baseline,
            current,
        )

    if current.failure == "no_tier_match" or current.matched_tier is None:
        message = current.error_message or "no tier selector matched a non-empty container"
        return _state_event(
            "no_tier_match",
            "critical",
            f"no_tier_match: {message}",
            baseline,
            current,
        )

    if current.item_count < profile.min_items or current.item_count > profile.max_items:
        details = (
            f"cardinality_out_of_bounds: item_count={current.item_count} outside "
            f"[{profile.min_items}, {profile.max_items}]"
        )
        return _state_event(
            "cardinality_out_of_bounds",
            "critical",
            details,
            baseline,
            current,
        )

    failing_required = [
        f"{field.name}={current.field_coverage.get(field.name, 0.0):.2f}"
        for field in profile.fields
        if field.required and current.field_coverage.get(field.name, 0.0) < 1.0
    ]
    if failing_required or current.failure == "schema_validation_failed":
        parts = [f"item_count={current.item_count}"]
        if failing_required:
            parts.append("required field coverage below 1.0: " + ", ".join(failing_required))
        else:
            parts.append(current.error_message or "schema validation failed")
        details = "schema_validation_failed: " + "; ".join(parts)
        return _state_event(
            "schema_validation_failed",
            "critical",
            details,
            baseline,
            current,
        )

    if current.skeleton_hash is None:
        details = (
            f"schema_validation_failed: item_count={current.item_count}; "
            "skeleton hash was not computed"
        )
        return _state_event(
            "schema_validation_failed",
            "critical",
            details,
            baseline,
            current,
        )

    return None


def _degradation_event(
    profile: SourceProfile,
    current: RunMetrics,
    baseline: RunMetrics | None,
) -> DriftEventPlan | None:
    conditions: list[tuple[DriftType, str]] = []

    if current.matched_tier is not None and current.matched_tier >= 2:
        conditions.append(("tier_fallback", f"tier_fallback: matched_tier={current.matched_tier}"))

    if profile.min_items <= current.item_count < profile.warn_low_items:
        conditions.append(
            (
                "cardinality_warning",
                "cardinality_warning: "
                f"item_count={current.item_count} within warning band "
                f"[{profile.min_items}, {profile.warn_low_items})",
            )
        )

    dropped: list[str] = []
    if baseline is not None:
        for field in profile.fields:
            if field.required:
                continue
            baseline_coverage = baseline.field_coverage.get(field.name, 0.0)
            current_coverage = current.field_coverage.get(field.name, 0.0)
            if baseline_coverage > 0.0 and current_coverage == 0.0:
                dropped.append(f"{field.name}=0.00 (baseline={baseline_coverage:.2f})")
    if dropped:
        conditions.append(("optional_field_drop", "optional_field_drop: " + ", ".join(dropped)))

    if not conditions:
        return None

    primary = conditions[0][0]
    details = f"item_count={current.item_count}; " + "; ".join(detail for _, detail in conditions)
    return _state_event(primary, "warning", details, baseline, current)


def _state_event(
    drift_type: DriftType,
    severity: Severity,
    details: str,
    baseline: RunMetrics | None,
    current: RunMetrics,
) -> DriftEventPlan:
    added, removed = _skeleton_diff(baseline, current)
    return DriftEventPlan(
        drift_type=drift_type,
        severity=severity,
        details=details,
        added_paths=added,
        removed_paths=removed,
    )


def _skeleton_changed_event(
    baseline: RunMetrics,
    current: RunMetrics,
) -> DriftEventPlan:
    added, removed = _skeleton_diff(baseline, current)
    details = f"skeleton_changed: added_paths={len(added)} removed_paths={len(removed)}"
    return DriftEventPlan(
        drift_type="skeleton_changed",
        severity="info",
        details=details,
        added_paths=added,
        removed_paths=removed,
    )


def _config_changed_event() -> DriftEventPlan:
    return DriftEventPlan(
        drift_type="config_changed",
        severity="info",
        details="config_changed: source contract changed; baseline invalidated",
    )


def _skeleton_diff(
    baseline: RunMetrics | None,
    current: RunMetrics,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if baseline is None or baseline.skeleton_hash is None or current.skeleton_hash is None:
        return (), ()
    added = tuple(sorted(set(current.skeleton_paths) - set(baseline.skeleton_paths)))
    removed = tuple(sorted(set(baseline.skeleton_paths) - set(current.skeleton_paths)))
    return added, removed


def _baseline_id(baseline: RunMetrics | None) -> int | None:
    return None if baseline is None else baseline.run_id


__all__ = [
    "DriftEventPlan",
    "DriftType",
    "EvaluationResult",
    "RunMetrics",
    "Severity",
    "SourceState",
    "evaluate_extracted",
    "evaluate_unavailable",
    "metrics_from_extraction",
]

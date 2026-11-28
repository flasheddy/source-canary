"""Offline tests for the pure unified five-state evaluator."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from source_canary.config import load_config
from source_canary.evaluator import (
    RunMetrics,
    evaluate_extracted,
    evaluate_unavailable,
    metrics_from_extraction,
)
from source_canary.exit_codes import (
    EXIT_CONTRACT_ERROR,
    EXIT_DEGRADED,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from source_canary.extract import extract_html, extract_json
from source_canary.models import SourceProfile

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SOURCES = REPO_ROOT / "sources.toml"


def _payload(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(scope="module")
def repo_profiles() -> dict[str, SourceProfile]:
    config = load_config(
        REPO_SOURCES,
        environ={},
        dotenv_path=FIXTURES / ".env-absent",
    )
    return config.sources


def _fedreg_metrics(
    profiles: dict[str, SourceProfile],
    fixture: str,
    run_id: int,
) -> RunMetrics:
    return metrics_from_extraction(
        extract_json(_payload(fixture), profiles["fedreg_documents"]),
        run_id=run_id,
    )


def _datagov_metrics(
    profiles: dict[str, SourceProfile],
    fixture: str,
    run_id: int,
) -> RunMetrics:
    return metrics_from_extraction(
        extract_html(_payload(fixture), profiles["datagov_datasets"]),
        run_id=run_id,
    )


def test_initial_healthy_sets_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    current = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)

    result = evaluate_extracted(profile, current, baseline=None, previous_status=None)

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert result.events == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 1


def test_healthy_with_matching_baseline_preserves_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert result.events == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_changed_skeleton_rotates_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "changed"
    assert result.exit_code == EXIT_SUCCESS
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "skeleton_changed"
    assert event.severity == "info"
    assert event.added_paths == ("fixture_extension:str",)
    assert event.removed_paths == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 2


def test_changed_with_strict_exits_degraded(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
        strict=True,
    )

    assert result.status == "changed"
    assert result.exit_code == EXIT_DEGRADED
    assert len(result.events) == 1
    assert result.events[0].drift_type == "skeleton_changed"
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 2


def test_changed_is_a_one_run_event_after_rotation(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    changed = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 2)

    first = evaluate_extracted(
        profile,
        changed,
        baseline=baseline,
        previous_status="healthy",
    )
    assert first.status == "changed"
    assert first.baseline_run_id == 2

    carried_forward = replace(changed, run_id=3)
    second = evaluate_extracted(
        profile,
        carried_forward,
        baseline=changed,
        previous_status=first.status,
    )

    assert second.status == "healthy"
    assert second.exit_code == EXIT_SUCCESS
    assert second.events == ()
    assert second.baseline_action == "preserve"
    assert second.baseline_run_id == 2


def test_degraded_tier_fallback_preserves_older_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    baseline = _datagov_metrics(repo_profiles, "datagov_datasets_healthy.html", 1)
    current = _datagov_metrics(repo_profiles, "datagov_datasets_degraded_tier2.html", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "degraded"
    assert result.exit_code == EXIT_DEGRADED
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "tier_fallback"
    assert event.severity == "warning"
    assert "matched_tier=2" in event.details
    assert event.added_paths or event.removed_paths
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_degraded_cardinality_warning_band(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=2, item_count=10)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert profile.min_items <= current.item_count < profile.warn_low_items
    assert result.status == "degraded"
    assert result.exit_code == EXIT_DEGRADED
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "cardinality_warning"
    assert event.severity == "warning"
    assert "item_count=10" in event.details
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_degraded_optional_field_drop(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    assert baseline.field_coverage["abstract"] > 0.0
    current = replace(
        baseline,
        run_id=2,
        field_coverage={**baseline.field_coverage, "abstract": 0.0},
    )

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert current.skeleton_hash == baseline.skeleton_hash
    assert result.status == "degraded"
    assert result.exit_code == EXIT_DEGRADED
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "optional_field_drop"
    assert event.severity == "warning"
    assert "abstract" in event.details
    assert event.added_paths == ()
    assert event.removed_paths == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_partial_optional_coverage_drop_is_not_degraded(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(
        baseline,
        run_id=2,
        field_coverage={**baseline.field_coverage, "abstract": 0.5},
    )

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert result.events == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_degraded_without_baseline_sets_current(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    current = _datagov_metrics(repo_profiles, "datagov_datasets_degraded_tier2.html", 5)

    result = evaluate_extracted(profile, current, baseline=None, previous_status=None)

    assert result.status == "degraded"
    assert result.exit_code == EXIT_DEGRADED
    assert len(result.events) == 1
    assert result.events[0].drift_type == "tier_fallback"
    assert result.events[0].added_paths == ()
    assert result.events[0].removed_paths == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 5


def test_parse_error_is_broken_and_preserves_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = metrics_from_extraction(
        extract_json(b"{not-json", profile),
        run_id=2,
    )

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "broken"
    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "parse_error"
    assert event.severity == "critical"
    assert event.added_paths == ()
    assert event.removed_paths == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_no_tier_match_is_broken_and_preserves_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    baseline = _datagov_metrics(repo_profiles, "datagov_datasets_healthy.html", 1)
    current = _datagov_metrics(repo_profiles, "datagov_datasets_broken.html", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert current.failure == "no_tier_match"
    assert result.status == "broken"
    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "no_tier_match"
    assert event.severity == "critical"
    assert event.added_paths == ()
    assert event.removed_paths == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_cardinality_out_of_bounds_is_broken(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=2, item_count=profile.min_items - 1)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert result.status == "broken"
    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "cardinality_out_of_bounds"
    assert event.severity == "critical"
    assert f"item_count={profile.min_items - 1}" in event.details
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_required_field_failure_is_broken_with_skeleton_diff(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = _fedreg_metrics(repo_profiles, "fedreg_documents_broken_schema.json", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
    )

    assert current.failure == "schema_validation_failed"
    assert current.skeleton_hash is not None
    assert result.status == "broken"
    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "schema_validation_failed"
    assert event.severity == "critical"
    assert "publication_date" in event.details
    assert "html_url" in event.details
    assert event.added_paths == ()
    assert event.removed_paths == ("publication_date:str",)
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_unavailable_transport_failure_preserves_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)

    result = evaluate_unavailable(
        error_message="connection timed out",
        baseline=baseline,
    )

    assert result.status == "unavailable"
    assert result.exit_code == EXIT_UNAVAILABLE
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "transport_unavailable"
    assert event.severity == "critical"
    assert event.added_paths == ()
    assert event.removed_paths == ()
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id == 1


def test_config_change_healthy_prepends_event_and_sets_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
        config_changed=True,
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert len(result.events) == 1
    event = result.events[0]
    assert event.drift_type == "config_changed"
    assert event.severity == "info"
    assert event.added_paths == ()
    assert event.removed_paths == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 2


def test_config_change_ignores_stale_baseline_for_classification(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 2)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
        config_changed=True,
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert len(result.events) == 1
    assert result.events[0].drift_type == "config_changed"
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 2


def test_config_change_broken_prepends_event_and_keeps_no_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = metrics_from_extraction(
        extract_json(b"{not-json", profile),
        run_id=2,
    )

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="healthy",
        config_changed=True,
    )

    assert result.status == "broken"
    assert result.exit_code == EXIT_CONTRACT_ERROR
    assert [event.drift_type for event in result.events] == ["config_changed", "parse_error"]
    assert result.events[0].severity == "info"
    assert result.events[1].severity == "critical"
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id is None


def test_config_change_unavailable_keeps_no_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)

    result = evaluate_unavailable(
        error_message="connection timed out",
        baseline=baseline,
        config_changed=True,
    )

    assert result.status == "unavailable"
    assert result.exit_code == EXIT_UNAVAILABLE
    assert [event.drift_type for event in result.events] == [
        "config_changed",
        "transport_unavailable",
    ]
    assert result.baseline_action == "preserve"
    assert result.baseline_run_id is None


def test_simulated_304_after_changed_is_healthy(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    changed = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 2)
    first = evaluate_extracted(
        profile,
        changed,
        baseline=baseline,
        previous_status="healthy",
    )
    assert first.baseline_run_id == 2

    carried_forward = replace(changed, run_id=3)
    second = evaluate_extracted(
        profile,
        carried_forward,
        baseline=changed,
        previous_status="changed",
    )

    assert second.status == "healthy"
    assert second.exit_code == EXIT_SUCCESS
    assert second.events == ()
    assert second.baseline_action == "preserve"
    assert second.baseline_run_id == 2


def test_simulated_304_after_degraded_stays_degraded(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    tier_one_baseline = _datagov_metrics(
        repo_profiles,
        "datagov_datasets_healthy.html",
        1,
    )
    degraded = _datagov_metrics(
        repo_profiles,
        "datagov_datasets_degraded_tier2.html",
        2,
    )
    first = evaluate_extracted(
        profile,
        degraded,
        baseline=tier_one_baseline,
        previous_status="healthy",
    )
    assert first.status == "degraded"
    assert first.baseline_run_id == 1

    carried_forward = replace(degraded, run_id=3)
    second = evaluate_extracted(
        profile,
        carried_forward,
        baseline=tier_one_baseline,
        previous_status="degraded",
    )

    assert second.status == "degraded"
    assert second.exit_code == EXIT_DEGRADED
    assert len(second.events) == 1
    assert second.events[0].drift_type == "tier_fallback"
    assert second.events[0].severity == "warning"
    assert second.baseline_action == "preserve"
    assert second.baseline_run_id == 1


def test_recovery_after_broken_sets_current_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=3)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="broken",
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert result.events == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 3


def test_recovery_after_degraded_sets_current_baseline(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    current = replace(baseline, run_id=4)

    result = evaluate_extracted(
        profile,
        current,
        baseline=baseline,
        previous_status="degraded",
    )

    assert result.status == "healthy"
    assert result.exit_code == EXIT_SUCCESS
    assert result.events == ()
    assert result.baseline_action == "set_current"
    assert result.baseline_run_id == 4


def test_event_details_use_field_names_and_counts_not_fixture_values(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    baseline = _fedreg_metrics(repo_profiles, "fedreg_documents_healthy.json", 1)
    broken = _fedreg_metrics(repo_profiles, "fedreg_documents_broken_schema.json", 2)
    changed = _fedreg_metrics(repo_profiles, "fedreg_documents_changed.json", 3)
    optional_drop = replace(
        baseline,
        run_id=4,
        field_coverage={**baseline.field_coverage, "abstract": 0.0},
    )

    results = (
        evaluate_extracted(
            profile,
            broken,
            baseline=baseline,
            previous_status="healthy",
        ),
        evaluate_extracted(
            profile,
            changed,
            baseline=baseline,
            previous_status="healthy",
        ),
        evaluate_extracted(
            profile,
            optional_drop,
            baseline=baseline,
            previous_status="healthy",
        ),
    )

    fixture_values = (
        "Synthetic Federal Document 01",
        "Synthetic abstract for federal document 01",
        "2026-00001",
        "Synthetic Dataset 01",
    )
    for result in results:
        for event in result.events:
            for value in fixture_values:
                assert value not in event.details

    schema_event = results[0].events[0]
    assert schema_event.drift_type == "schema_validation_failed"
    assert "publication_date" in schema_event.details
    assert "html_url" in schema_event.details
    assert "item_count=20" in schema_event.details

    optional_event = results[2].events[0]
    assert optional_event.drift_type == "optional_field_drop"
    assert "abstract" in optional_event.details
    assert "item_count=20" in optional_event.details

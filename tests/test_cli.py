"""Offline CLI contract tests for validate, check, report, and list."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import cast

import httpx
import pytest

import source_canary
from source_canary.cli import main
from source_canary.db import CanaryStore
from source_canary.exit_codes import (
    EXIT_CONTRACT_ERROR,
    EXIT_DEGRADED,
    EXIT_EX_USAGE,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from source_canary.http import HttpTransport
from source_canary.models import Settings

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SOURCES = REPO_ROOT / "sources.toml"
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
CHECKED_AT = "2026-01-02T03:04:05Z"
REPORT_DATE = "2026-01-02"
LATER_NOW = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

Handler = Callable[[httpx.Request], httpx.Response]

_SETTINGS_BLOCK = """\
[settings]
user_agent = "source-canary-cli-test/1.0"
timeout_seconds = 5.0
min_interval_seconds = 0.0
max_response_bytes = 1048576
allowed_hosts = ["example.com"]

"""

_SOURCE_BLOCK = """\
[sources.{slug}]
name = "{name}"
url = "https://example.com/{slug}"
kind = "json"
enabled = true
items_mode = "objects"
min_items = 5
warn_low_items = 15
max_items = 50

[[sources.{slug}.tiers]]
tier = 1
selector = "results"
description = "Primary results array"

[[sources.{slug}.fields]]
name = "document_number"
selector = "document_number"
field_type = "string"
required = true

[[sources.{slug}.fields]]
name = "title"
selector = "title"
field_type = "string"
required = true

[[sources.{slug}.fields]]
name = "publication_date"
selector = "publication_date"
field_type = "iso_date"
required = true

[[sources.{slug}.fields]]
name = "html_url"
selector = "html_url"
field_type = "url"
required = true

"""


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "sources.toml"
    path.write_text(
        _SETTINGS_BLOCK
        + _SOURCE_BLOCK.format(slug="alpha", name="Alpha Documents")
        + _SOURCE_BLOCK.format(slug="beta", name="Beta Documents"),
        encoding="utf-8",
    )
    return path


def _json_ok(fixture: str) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        content=(FIXTURES / fixture).read_bytes(),
    )


def _healthy_handler(_request: httpx.Request) -> httpx.Response:
    return _json_ok("fedreg_documents_healthy.json")


def _unexpected_handler(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url}")


@dataclass
class MockTransportFactory:
    """Builds offline transports from a shared httpx mock handler."""

    handler: Handler
    environ: Mapping[str, str] | None = None
    clients: list[httpx.Client] = field(default_factory=list)

    def __call__(self, settings: Settings) -> HttpTransport:
        client = httpx.Client(
            transport=httpx.MockTransport(self.handler),
            follow_redirects=False,
            trust_env=False,
        )
        self.clients.append(client)
        return HttpTransport(
            settings,
            client=client,
            sleep=lambda _seconds: None,
            environ={} if self.environ is None else self.environ,
        )

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.clients.clear()


@pytest.fixture
def make_transport() -> Iterator[Callable[..., MockTransportFactory]]:
    factories: list[MockTransportFactory] = []

    def make(
        handler: Handler,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> MockTransportFactory:
        factory = MockTransportFactory(handler, environ=environ)
        factories.append(factory)
        return factory

    yield make
    for factory in factories:
        factory.close()


def _manifest(out_dir: Path) -> dict[str, object]:
    payload: object = json.loads((out_dir / "sources.json").read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return cast("dict[str, object]", payload)


def _entry(payload: dict[str, object], slug: str) -> dict[str, object]:
    sources = payload["sources"]
    assert isinstance(sources, list)
    for entry in cast("list[object]", sources):
        assert isinstance(entry, dict)
        mapping = cast("dict[str, object]", entry)
        if mapping.get("slug") == slug:
            return mapping
    raise AssertionError(f"missing manifest entry for {slug}")


def _check_args(config: Path, db: Path, out_dir: Path, *extra: str) -> list[str]:
    return [
        "check",
        "--config",
        str(config),
        "--db",
        str(db),
        "--out-dir",
        str(out_dir),
        *extra,
    ]


def test_help_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_no_args_prints_help_and_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_version_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == EXIT_SUCCESS
    assert capsys.readouterr().out.strip() == f"source-canary {version('source-canary')}"


def test_package_version_falls_back_when_distribution_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(source_canary, "version", missing)
    assert source_canary.package_version() == "0.0.0+unknown"


def test_invalid_option_exits_usage() -> None:
    assert main(["--definitely-not-a-flag"]) == EXIT_EX_USAGE


def test_module_entrypoint_exits_success() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "source_canary", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT_SUCCESS
    assert "usage:" in result.stdout.lower()


def test_validate_valid_config_human_and_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)

    assert main(["validate", "--config", str(config_path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "configuration valid" in captured.out
    assert "2 source" in captured.out
    assert captured.err == ""

    assert main(["validate", "--config", str(config_path), "--json"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"valid": True, "source_count": 2}
    assert captured.err == ""


def test_validate_invalid_config_returns_usage_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "broken.toml"
    config_path.write_text("[settings\nuser_agent = 1\n", encoding="utf-8")

    assert main(["validate", "--config", str(config_path)]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err

    assert main(["validate", "--config", str(config_path), "--json"]) == EXIT_EX_USAGE
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["valid"] is False
    assert isinstance(payload["error"], str)
    assert payload["error"]
    assert captured.err == ""


def test_list_without_database_reports_unprobed_and_does_not_create_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"

    code = main(["list", "--config", str(config_path), "--db", str(db_path)])
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert captured.err == ""
    assert "alpha" in captured.out
    assert "beta" in captured.out
    assert "unprobed" in captured.out
    assert not db_path.exists()

    assert main(["list", "--config", str(config_path), "--db", str(db_path), "--json"]) == 0
    captured = capsys.readouterr()
    payload: object = json.loads(captured.out)
    assert isinstance(payload, list)
    rows = [cast("dict[str, object]", entry) for entry in cast("list[object]", payload)]
    assert [entry["slug"] for entry in rows] == ["alpha", "beta"]
    for entry in rows:
        assert entry["latest_status"] == "unprobed"
        assert entry["tier_count"] == 1
        assert entry["enabled"] is True
        assert entry["kind"] == "json"
        assert str(entry["url"]).startswith("https://example.com/")
    assert not db_path.exists()


def test_list_with_database_shows_latest_statuses(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    assert (
        main(
            _check_args(config_path, db_path, out_dir),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    assert (
        main(
            ["list", "--config", str(config_path), "--db", str(db_path), "--json"],
        )
        == EXIT_SUCCESS
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert [entry["latest_status"] for entry in payload] == ["healthy", "healthy"]

    assert main(["list", "--config", str(config_path), "--db", str(db_path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "Slug" in captured.out
    assert "Latest" in captured.out
    assert "healthy" in captured.out


def test_list_and_report_use_readonly_database_without_modifying_it(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    check_out = tmp_path / "check-out"
    report_out = tmp_path / "report-out"

    assert (
        main(
            _check_args(config_path, db_path, check_out, "--source", "alpha"),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)

    before = db_path.read_bytes()
    db_path.chmod(0o444)

    assert main(["list", "--config", str(config_path), "--db", str(db_path)]) == EXIT_SUCCESS
    capsys.readouterr()
    assert (
        main(
            [
                "report",
                "--config",
                str(config_path),
                "--db",
                str(db_path),
                "--out-dir",
                str(report_out),
            ],
            now=LATER_NOW,
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    assert db_path.read_bytes() == before
    assert db_path.stat().st_mode & 0o777 == 0o444
    assert (report_out / "sources.json").is_file()
    assert (report_out / "changes.json").is_file()
    assert (report_out / "reports" / f"{REPORT_DATE}.md").is_file()


def test_check_initial_healthy_creates_database_and_all_artifacts(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    code = main(
        _check_args(config_path, db_path, out_dir),
        now=FIXED_NOW,
        transport_factory=make_transport(_healthy_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert captured.err == ""
    assert "alpha" in captured.out
    assert "healthy" in captured.out
    assert "200" in captured.out
    assert db_path.exists()
    assert (out_dir / "sources.json").is_file()
    assert (out_dir / "changes.json").is_file()
    assert (out_dir / "reports" / f"{REPORT_DATE}.md").is_file()

    payload = _manifest(out_dir)
    assert payload["summary"] == {
        "total": 2,
        "healthy": 2,
        "changed": 0,
        "degraded": 0,
        "broken": 0,
        "unavailable": 0,
        "unprobed": 0,
    }
    assert payload["generated_at"] == CHECKED_AT
    assert _entry(payload, "alpha")["last_state"] is not None

    changes = json.loads((out_dir / "changes.json").read_text(encoding="utf-8"))
    assert changes["total_events"] == 0
    assert changes["report_date"] == REPORT_DATE
    assert changes["events"] == []

    report = (out_dir / "reports" / f"{REPORT_DATE}.md").read_text(encoding="utf-8")
    assert f"Source Canary Daily Report: {REPORT_DATE}" in report
    assert "alpha" in report

    with CanaryStore.open(db_path) as store:
        assert store.get_latest_probe_run("alpha") is not None
        assert store.get_latest_probe_run("beta") is not None


def test_check_json_output_shape(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha", "--json"),
        now=FIXED_NOW,
        transport_factory=make_transport(_healthy_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert set(payload) == {"checked_at", "report_date", "exit_code", "results"}
    assert payload["checked_at"] == CHECKED_AT
    assert payload["report_date"] == REPORT_DATE
    assert payload["exit_code"] == EXIT_SUCCESS

    assert len(payload["results"]) == 1
    result = payload["results"][0]
    assert set(result) == {
        "slug",
        "status",
        "exit_code",
        "run_id",
        "config_changed",
        "error_message",
    }
    assert result["slug"] == "alpha"
    assert result["status"] == "healthy"
    assert result["exit_code"] == EXIT_SUCCESS
    assert result["run_id"] == 1
    assert result["config_changed"] is False
    assert result["error_message"] is None


def test_check_source_only_probes_selected_source(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return _json_ok("fedreg_documents_healthy.json")

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha", "--json"),
        now=FIXED_NOW,
        transport_factory=make_transport(handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert requested == ["/alpha"]
    assert json.loads(captured.out)["results"][0]["slug"] == "alpha"

    payload = _manifest(out_dir)
    assert _entry(payload, "alpha")["last_state"] is not None
    assert _entry(payload, "beta")["last_state"] is None
    summary = payload["summary"]
    assert isinstance(summary, dict)
    assert cast("dict[str, object]", summary)["unprobed"] == 1


def test_check_unknown_source_returns_usage_error_without_creating_db(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "does-not-exist"),
        now=FIXED_NOW,
        transport_factory=make_transport(_unexpected_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "does-not-exist" in captured.err
    assert not db_path.exists()
    assert not out_dir.exists()


def test_check_partial_run_merges_prior_source_state(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    assert (
        main(
            _check_args(config_path, db_path, out_dir, "--source", "alpha"),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    assert (
        main(
            _check_args(config_path, db_path, out_dir, "--source", "beta"),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    payload = _manifest(out_dir)
    alpha = _entry(payload, "alpha")["last_state"]
    beta = _entry(payload, "beta")["last_state"]
    assert isinstance(alpha, dict)
    assert isinstance(beta, dict)
    assert alpha["run_id"] == 1
    assert alpha["status"] == "healthy"
    assert beta["run_id"] == 2
    assert beta["status"] == "healthy"

    with CanaryStore.open(db_path) as store:
        latest_alpha = store.get_latest_probe_run("alpha")
        assert latest_alpha is not None
        assert latest_alpha.run_id == 1


def test_check_broken_source_exits_contract_error(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_ok("fedreg_documents_broken_schema.json")

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha", "--json"),
        now=FIXED_NOW,
        transport_factory=make_transport(handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_CONTRACT_ERROR
    payload = json.loads(captured.out)
    assert payload["exit_code"] == EXIT_CONTRACT_ERROR
    assert payload["results"][0]["status"] == "broken"
    assert payload["results"][0]["error_message"]

    changes: object = json.loads((out_dir / "changes.json").read_text(encoding="utf-8"))
    assert isinstance(changes, dict)
    drift = cast("dict[str, object]", changes)
    assert drift["total_events"] == 1
    events = drift["events"]
    assert isinstance(events, list)
    first = cast("dict[str, object]", cast("list[object]", events)[0])
    assert first["slug"] == "alpha"
    assert first["drift_type"] == "schema_validation_failed"


def test_check_unavailable_source_exits_unavailable(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed", request=request)

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha", "--json"),
        now=FIXED_NOW,
        transport_factory=make_transport(handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_UNAVAILABLE
    payload = json.loads(captured.out)
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert payload["results"][0]["status"] == "unavailable"
    assert payload["results"][0]["run_id"] == 1


def test_check_strict_changed_exits_degraded(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"
    responses = iter(
        [
            _json_ok("fedreg_documents_healthy.json"),
            _json_ok("fedreg_documents_changed.json"),
        ]
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return next(responses)

    factory = make_transport(handler)
    assert (
        main(
            _check_args(config_path, db_path, out_dir, "--source", "alpha"),
            now=FIXED_NOW,
            transport_factory=factory,
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha", "--strict", "--json"),
        now=FIXED_NOW,
        transport_factory=factory,
    )
    captured = capsys.readouterr()

    assert code == EXIT_DEGRADED
    payload = json.loads(captured.out)
    assert payload["results"][0]["status"] == "changed"
    assert payload["results"][0]["exit_code"] == EXIT_DEGRADED
    assert payload["results"][0]["run_id"] == 2


def test_check_invalid_config_returns_usage_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "broken.toml"
    config_path.write_text("[settings\n", encoding="utf-8")

    code = main(
        _check_args(config_path, tmp_path / "canary.db", tmp_path / "out"),
        now=FIXED_NOW,
    )
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "error:" in captured.err
    assert not (tmp_path / "canary.db").exists()


def test_check_artifact_failure_returns_unavailable(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"
    out_dir.write_text("not a directory", encoding="utf-8")

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha"),
        now=FIXED_NOW,
        transport_factory=make_transport(_healthy_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_UNAVAILABLE
    assert captured.out == ""
    assert "error:" in captured.err


def test_report_default_writes_all_artifacts_for_latest_run_date(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    check_out = tmp_path / "check-out"
    report_out = tmp_path / "report-out"

    assert (
        main(
            _check_args(config_path, db_path, check_out, "--source", "alpha"),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--out-dir",
            str(report_out),
        ],
        now=LATER_NOW,
    )
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert REPORT_DATE in captured.out
    assert "sources.json" in captured.out
    assert "changes.json" in captured.out
    assert (report_out / "sources.json").is_file()
    assert (report_out / "changes.json").is_file()
    assert (report_out / "reports" / f"{REPORT_DATE}.md").is_file()
    assert not (report_out / "reports" / "2026-03-04.md").exists()

    payload = _manifest(report_out)
    alpha = _entry(payload, "alpha")["last_state"]
    assert isinstance(alpha, dict)
    assert alpha["run_id"] == 1
    assert _entry(payload, "beta")["last_state"] is None


def test_report_historical_date_writes_only_the_report(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    assert (
        main(
            _check_args(config_path, db_path, out_dir),
            now=FIXED_NOW,
            transport_factory=make_transport(_healthy_handler),
        )
        == EXIT_SUCCESS
    )
    capsys.readouterr()

    sources_before = (out_dir / "sources.json").read_bytes()
    changes_before = (out_dir / "changes.json").read_bytes()

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--out-dir",
            str(out_dir),
            "--date",
            REPORT_DATE,
            "--json",
        ],
        now=LATER_NOW,
    )
    captured = capsys.readouterr()

    assert code == EXIT_SUCCESS
    payload = json.loads(captured.out)
    assert set(payload) == {"report_date", "written"}
    assert payload["report_date"] == REPORT_DATE
    assert payload["written"] == [str(out_dir / "reports" / f"{REPORT_DATE}.md")]
    assert Path(payload["written"][0]).is_file()
    assert (out_dir / "sources.json").read_bytes() == sources_before
    assert (out_dir / "changes.json").read_bytes() == changes_before


@pytest.mark.parametrize(
    "value",
    ["2026-13-01", "2026-1-2", "01/02/2026", "not-a-date"],
)
def test_report_invalid_date_returns_usage_error(
    tmp_path: Path,
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    out_dir = tmp_path / "out"

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(tmp_path / "canary.db"),
            "--out-dir",
            str(out_dir),
            "--date",
            value,
        ],
        now=FIXED_NOW,
    )
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "date" in captured.err
    assert not (tmp_path / "canary.db").exists()
    assert not out_dir.exists()


def test_report_invalid_config_returns_usage_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "broken.toml"
    config_path.write_text("[settings\n", encoding="utf-8")

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(tmp_path / "canary.db"),
            "--out-dir",
            str(tmp_path / "out"),
        ],
        now=FIXED_NOW,
    )
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "error:" in captured.err


def test_report_without_database_writes_unprobed_artifacts_without_creating_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    historical_out = tmp_path / "historical-out"
    default_out = tmp_path / "default-out"

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--out-dir",
            str(historical_out),
            "--date",
            REPORT_DATE,
        ],
        now=FIXED_NOW,
    )
    capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert not db_path.exists()
    report = historical_out / "reports" / f"{REPORT_DATE}.md"
    assert report.is_file()
    assert "unprobed" in report.read_text(encoding="utf-8")
    assert not (historical_out / "sources.json").exists()
    assert not (historical_out / "changes.json").exists()

    code = main(
        [
            "report",
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--out-dir",
            str(default_out),
        ],
        now=FIXED_NOW,
    )
    capsys.readouterr()

    assert code == EXIT_SUCCESS
    assert not db_path.exists()
    assert (default_out / "sources.json").is_file()
    assert (default_out / "changes.json").is_file()
    assert (default_out / "reports" / f"{REPORT_DATE}.md").is_file()


def test_list_corrupt_schema_version_returns_unavailable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    finally:
        connection.close()

    code = main(["list", "--config", str(config_path), "--db", str(db_path)])
    captured = capsys.readouterr()

    assert code == EXIT_UNAVAILABLE
    assert captured.out == ""
    assert "error:" in captured.err


# ---------------------------------------------------------------------------
# Audit regressions
# ---------------------------------------------------------------------------


def test_check_out_dir_file_fails_before_creating_database(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _write_config(tmp_path)
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"
    out_dir.write_text("not a directory", encoding="utf-8")

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha"),
        now=FIXED_NOW,
        transport_factory=make_transport(_healthy_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_UNAVAILABLE
    assert captured.out == ""
    assert "error:" in captured.err
    assert not db_path.exists()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(('selector = "results"', 'selector = "div["'), id="tier"),
        pytest.param(('selector = "title"', 'selector = "h2["'), id="field"),
    ],
)
def test_validate_rejects_invalid_css_selectors(
    tmp_path: Path,
    case: tuple[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, replacement = case
    source = (
        _SOURCE_BLOCK.format(slug="alpha", name="Alpha Documents")
        .replace('kind = "json"', 'kind = "html"')
        .replace(target, replacement, 1)
    )
    config_path = tmp_path / "sources.toml"
    config_path.write_text(_SETTINGS_BLOCK + source, encoding="utf-8")

    code = main(["validate", "--config", str(config_path)])
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "error:" in captured.err


def test_check_disabled_source_slug_is_a_usage_error(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _SOURCE_BLOCK.format(slug="alpha", name="Alpha Documents").replace(
        "enabled = true", "enabled = false"
    )
    config_path = tmp_path / "sources.toml"
    config_path.write_text(_SETTINGS_BLOCK + source, encoding="utf-8")
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"

    code = main(
        _check_args(config_path, db_path, out_dir, "--source", "alpha"),
        now=FIXED_NOW,
        transport_factory=make_transport(_unexpected_handler),
    )
    captured = capsys.readouterr()

    assert code == EXIT_EX_USAGE
    assert captured.out == ""
    assert "alpha" in captured.err
    assert not db_path.exists()
    assert not out_dir.exists()


def test_check_repo_sec_healthy_and_artifact_contract_keys(
    tmp_path: Path,
    make_transport: Callable[..., MockTransportFactory],
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "canary.db"
    out_dir = tmp_path / "out"
    environment = {"SEC_USER_AGENT": "source-canary-tests/0.1.0"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "data.sec.gov":
            return _json_ok("sec_edgar_submissions_healthy.json")
        return _json_ok("fedreg_documents_broken_schema.json")

    code = main(
        _check_args(
            REPO_SOURCES,
            db_path,
            out_dir,
            "--source",
            "sec_edgar_submissions",
            "--source",
            "fedreg_documents",
            "--json",
        ),
        now=FIXED_NOW,
        environ=environment,
        transport_factory=make_transport(handler, environ=environment),
    )
    captured = capsys.readouterr()

    assert code == EXIT_CONTRACT_ERROR
    payload = json.loads(captured.out)
    results = {result["slug"]: result for result in payload["results"]}
    assert results["sec_edgar_submissions"]["status"] == "healthy"
    assert results["sec_edgar_submissions"]["exit_code"] == EXIT_SUCCESS
    assert results["fedreg_documents"]["status"] == "broken"
    assert results["fedreg_documents"]["exit_code"] == EXIT_CONTRACT_ERROR

    manifest = _manifest(out_dir)
    assert set(manifest) == {"schema_version", "generated_at", "summary", "sources"}
    assert manifest["schema_version"] == "1.0"
    assert manifest["generated_at"] == CHECKED_AT
    summary = manifest["summary"]
    assert isinstance(summary, dict)
    assert set(cast("dict[str, object]", summary)) == {
        "total",
        "healthy",
        "changed",
        "degraded",
        "broken",
        "unavailable",
        "unprobed",
    }
    assert summary == {
        "total": 3,
        "healthy": 1,
        "changed": 0,
        "degraded": 0,
        "broken": 1,
        "unavailable": 0,
        "unprobed": 1,
    }

    sec_entry = _entry(manifest, "sec_edgar_submissions")
    assert set(sec_entry) == {
        "slug",
        "name",
        "url",
        "kind",
        "enabled",
        "items_mode",
        "preflight_readiness",
        "bounds",
        "tiers",
        "fields",
        "last_state",
    }
    assert sec_entry["preflight_readiness"] == "ok"
    assert set(cast("dict[str, object]", sec_entry["bounds"])) == {
        "min_items",
        "warn_low_items",
        "max_items",
    }
    tiers = cast("list[object]", sec_entry["tiers"])
    assert len(tiers) == 1
    assert set(cast("dict[str, object]", tiers[0])) == {"tier", "selector", "description"}
    fields = cast("list[object]", sec_entry["fields"])
    assert len(fields) == 5
    for field_entry in fields:
        assert set(cast("dict[str, object]", field_entry)) == {
            "name",
            "selector",
            "attr",
            "field_type",
            "pattern",
            "required",
        }

    sec_state = sec_entry["last_state"]
    assert isinstance(sec_state, dict)
    typed_sec_state = cast("dict[str, object]", sec_state)
    assert set(typed_sec_state) == {
        "run_id",
        "status",
        "preflight_readiness",
        "active_tier",
        "active_selector",
        "checked_at",
        "http_status",
        "not_modified",
        "latency_ms",
        "item_count",
        "field_coverage",
        "skeleton_hash",
        "baseline_skeleton_hash",
        "error_message",
    }
    assert typed_sec_state["status"] == "healthy"
    assert typed_sec_state["preflight_readiness"] == "ok"
    assert typed_sec_state["active_tier"] == 1
    assert typed_sec_state["active_selector"] == "filings.recent"
    assert typed_sec_state["http_status"] == 200
    assert typed_sec_state["not_modified"] is False
    assert typed_sec_state["item_count"] == 60
    assert typed_sec_state["error_message"] is None
    assert typed_sec_state["skeleton_hash"] is not None
    assert typed_sec_state["baseline_skeleton_hash"] == typed_sec_state["skeleton_hash"]
    coverage = typed_sec_state["field_coverage"]
    assert isinstance(coverage, dict)
    assert set(cast("dict[str, object]", coverage)) == {
        "accessionNumber",
        "filingDate",
        "form",
        "primaryDocument",
        "reportDate",
    }

    fedreg_state = _entry(manifest, "fedreg_documents")["last_state"]
    assert isinstance(fedreg_state, dict)
    typed_fedreg_state = cast("dict[str, object]", fedreg_state)
    assert typed_fedreg_state["status"] == "broken"
    assert typed_fedreg_state["preflight_readiness"] == "blocked"
    assert typed_fedreg_state["active_tier"] is None
    assert typed_fedreg_state["active_selector"] is None
    assert typed_fedreg_state["error_message"] is not None

    changes: object = json.loads((out_dir / "changes.json").read_text(encoding="utf-8"))
    assert isinstance(changes, dict)
    typed_changes = cast("dict[str, object]", changes)
    assert set(typed_changes) == {
        "schema_version",
        "generated_at",
        "report_date",
        "total_events",
        "events",
    }
    assert typed_changes["schema_version"] == "1.0"
    assert typed_changes["generated_at"] == CHECKED_AT
    assert typed_changes["report_date"] == REPORT_DATE
    assert typed_changes["total_events"] == 1
    events = cast("list[object]", typed_changes["events"])
    assert len(events) == 1
    event = cast("dict[str, object]", events[0])
    assert set(event) == {
        "event_id",
        "run_id",
        "slug",
        "detected_at",
        "severity",
        "drift_type",
        "previous_status",
        "current_status",
        "previous_skeleton_hash",
        "current_skeleton_hash",
        "previous_tier",
        "current_tier",
        "added_paths",
        "removed_paths",
        "details",
    }
    assert event["slug"] == "fedreg_documents"
    assert event["severity"] == "critical"
    assert event["drift_type"] == "schema_validation_failed"
    assert event["previous_status"] is None
    assert event["current_status"] == "broken"
    assert event["previous_skeleton_hash"] is None
    assert event["current_skeleton_hash"] is not None
    assert event["previous_tier"] is None
    assert event["current_tier"] == 1
    assert isinstance(event["added_paths"], list)
    assert isinstance(event["removed_paths"], list)
    assert isinstance(event["details"], str)
    assert event["details"]

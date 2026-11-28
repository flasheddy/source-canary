"""Smoke tests for the domain-neutral CLI harness."""

from __future__ import annotations

import subprocess
import sys

import pytest

from source_canary.cli import main
from source_canary.exit_codes import EXIT_EX_USAGE, EXIT_SUCCESS


def test_help_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_no_args_exits_success() -> None:
    assert main([]) == EXIT_SUCCESS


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

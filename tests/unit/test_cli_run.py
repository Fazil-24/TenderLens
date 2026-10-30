"""`tenderlens run` through the CLI: the demo click path of phase 5, offline."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tenderlens.cli import app
from tenderlens.config import get_settings

runner = CliRunner()


def _tender(cli_env: Path) -> str:
    result = runner.invoke(app, ["tender", "create", "CLI demo"])
    assert result.exit_code == 0
    return result.output.strip()


def _ingest(tender: str, path: Path, *extra: str) -> None:
    result = runner.invoke(app, ["ingest", str(path), "--tender", tender, *extra])
    assert result.exit_code == 0, result.output


def test_run_prints_one_line_per_bid_with_verdicts_and_review_marks(
    cli_env: Path, synthetic_demo: Path
) -> None:
    tender = _tender(cli_env)
    _ingest(tender, synthetic_demo / "rfp.pdf", "--role", "rfp")
    _ingest(tender, synthetic_demo / "bids" / "bid_01.pdf", "--bid-id", "A")
    _ingest(tender, synthetic_demo / "bids" / "bid_02.pdf", "--bid-id", "B")
    result = runner.invoke(app, ["run", tender, "--offline"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "[offline (rule-based stand-in)]" in out and "criteria v1: 4 mandatory, 7 weighted" in out
    assert re.search(r"A: OK\s+needs_review=0\s+M1=PASS M2=PASS M3=PASS M4=PASS", out)
    assert re.search(r"B: OK\s+needs_review=0\s+M1=PASS M2=PASS M3=PASS M4=PASS", out)
    assert "(* = needs review)" in out
    verify = runner.invoke(app, ["audit", "verify", tender])
    assert verify.exit_code == 0 and "chain intact" in verify.output


def test_run_fails_clearly_for_an_unknown_tender_or_a_tender_without_an_rfp(
    cli_env: Path, synthetic_demo: Path
) -> None:
    unknown = runner.invoke(app, ["run", "tnd_missing", "--offline"])
    assert unknown.exit_code == 1 and "unknown tender" in unknown.output
    tender = _tender(cli_env)
    _ingest(tender, synthetic_demo / "bids" / "bid_01.pdf", "--bid-id", "A")
    no_rfp = runner.invoke(app, ["run", tender, "--offline"])
    assert no_rfp.exit_code == 1 and "exactly one RFP" in no_rfp.output


def test_online_without_any_credentials_is_a_clear_configuration_error(
    cli_env: Path, synthetic_demo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    get_settings.cache_clear()
    tender = _tender(cli_env)
    _ingest(tender, synthetic_demo / "rfp.pdf", "--role", "rfp")
    _ingest(tender, synthetic_demo / "bids" / "bid_01.pdf", "--bid-id", "A")
    result = runner.invoke(app, ["run", tender, "--online"])
    assert result.exit_code == 1 and "no LLM provider is configured" in result.output
    get_settings.cache_clear()

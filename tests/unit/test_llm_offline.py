"""Offline mode (TENDERLENS_OFFLINE=1): the deterministic model, end to end and on the CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session
from tests.unit.llm_support import TENDER, event_types, licence_page, licence_prompt
from typer.testing import CliRunner

from tenderlens.cli import app
from tenderlens.config import Settings
from tenderlens.core.errors import FatalError
from tenderlens.core.normalise import normalise
from tenderlens.llm.fake import OFFLINE_RESPONDERS, OfflineChatModel
from tenderlens.llm.healthcheck import NOT_FOUND, LicenceCheck, quote_is_on_page
from tenderlens.llm.providers import ProviderChain, build_providers
from tenderlens.llm.runner import LlmRunner, SessionRecorder

runner_cli = CliRunner()


def _offline_runner(session: Session) -> LlmRunner:
    settings = Settings(offline=True, cache_enabled=False)
    return LlmRunner(
        settings, ProviderChain(build_providers(settings), settings),
        recorder=SessionRecorder(session, TENDER, "run_offline"), tender_id=TENDER,
        run_id="run_offline",
    )


def _ask(runner: LlmRunner, text: str, number: int) -> Any:
    return runner.run(
        licence_prompt(), LicenceCheck, step="licence_check",
        trusted={"page_number": str(number)}, untrusted={"page_text": text},
        validators=[quote_is_on_page(text)],
    )


# bid_01 English PASS, bid_04 Arabic PASS with Arabic-Indic dates, bid_05 English expired,
# bid_09 Arabic PASS; the licence number is the evidence for a PASS, the date for a FAIL.
@pytest.mark.parametrize("bid_id", ["bid_01", "bid_04", "bid_09", "bid_05"])
def test_the_offline_model_reads_the_licence_page_like_the_ground_truth(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any], bid_id: str
) -> None:
    text, number, m1 = licence_page(synthetic_full, truth, bid_id)
    with Session(engine) as session:
        result = _ask(_offline_runner(session), text, number)
    assert result.ok and result.provider == "offline" and result.calls == 1
    answer = result.value
    assert answer.page == number
    if m1["verdict"] == "PASS":
        assert answer.licence_number == m1["evidence_text"]
    else:  # expired: the planted evidence is the expiry date
        assert answer.expiry_date == normalise(m1["evidence_text"]).replace("/", "-")
    assert normalise(answer.quote) in normalise(text)  # the citation is on the page


def test_a_page_without_a_licence_gives_not_found(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any]
) -> None:
    text, _, _ = licence_page(synthetic_full, truth, "bid_01")
    cover = text.split("Licence number")[0]  # everything before the licence facts
    with Session(engine) as session:
        result = _ask(_offline_runner(session), cover, 1)
    assert result.ok and result.value.licence_number == NOT_FOUND


def test_offline_answers_are_deterministic(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any]
) -> None:
    text, number, _ = licence_page(synthetic_full, truth, "bid_01")
    with Session(engine) as session:
        first = _ask(_offline_runner(session), text, number)
        second = _ask(_offline_runner(session), text, number)
    assert first.output_hash == second.output_hash and first.input_hash == second.input_hash


def test_offline_calls_are_audited_like_online_ones(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any]
) -> None:
    text, number, _ = licence_page(synthetic_full, truth, "bid_01")
    with Session(engine) as session:
        _ask(_offline_runner(session), text, number)
        session.commit()
        assert event_types(session) == ["llm_call"]


def test_the_offline_model_needs_a_registered_responder() -> None:
    from pydantic import BaseModel

    class Unregistered(BaseModel):
        value: str

    assert LicenceCheck in OFFLINE_RESPONDERS
    with pytest.raises(FatalError, match="no offline responder"):
        OfflineChatModel().with_structured_output(Unregistered)
    with pytest.raises(FatalError, match="structured output"):
        OfflineChatModel().invoke("hello")


def test_cli_offline_check_reads_a_synthetic_bid(
    synthetic_demo: Path, truth: dict[str, Any]
) -> None:
    result = runner_cli.invoke(
        app, ["llm", "check", str(synthetic_demo / "bids" / "bid_01.pdf"), "--offline"]
    )
    assert result.exit_code == 0, result.output
    assert "status      : OK" in result.output and "offline / offline" in result.output
    assert "chain intact" in result.output
    answer = json.loads(next(line for line in result.output.splitlines() if "answer" in line).split(
        ":", 1
    )[1])
    assert answer["licence_number"] == truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"]


def test_cli_check_fails_clearly_when_the_bid_has_no_licence_page(
    tmp_path: Path, truth: dict[str, Any]
) -> None:
    from evals.generate import DEFAULT_SEED, generate

    missing = next(
        b for b, v in truth["bids"].items()
        if v["mandatory"]["M1"]["verdict"] == "NOT_FOUND" and not v["scanned"]
    )
    generate(tmp_path, DEFAULT_SEED, only={int(missing.split("_")[1])})  # own folder: no pollution
    path = tmp_path / "bids" / f"{missing}.pdf"
    result = runner_cli.invoke(app, ["llm", "check", str(path), "--offline"])
    assert result.exit_code == 1 and "no trade licence page" in result.output

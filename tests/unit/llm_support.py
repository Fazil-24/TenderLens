"""Helpers for the LLM-layer tests: scripted providers and a runner wired to a real session."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.models import DocumentRole
from tenderlens.core.steps.intake import extract_document
from tenderlens.llm.cache import ResponseCache
from tenderlens.llm.fake import ScriptedChatModel
from tenderlens.llm.healthcheck import LicenceCheck
from tenderlens.llm.prompting import PromptTemplate, load_prompt
from tenderlens.llm.providers import CircuitBreaker, Provider, ProviderChain
from tenderlens.llm.runner import LlmRunner, SessionRecorder
from tenderlens.store import audit

TENDER = "tnd_llm"
RUN = "run_llm"


def _committed_truth() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "data" / "synthetic" / "ground_truth.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


# Real licence numbers from the committed synthetic ground truth, for scripted model answers.
LICENCE_NUMBERS: list[str] = [
    bid["mandatory"]["M1"]["evidence_text"]
    for bid in _committed_truth()["bids"].values()
    if bid["mandatory"]["M1"]["verdict"] == "PASS" and bid["language"] == "en"
][:8]
# Real expiry dates (yyyy-mm-dd) from the committed ground truth: expired English-bid licences.
EXPIRY_DATES: list[str] = [
    bid["mandatory"]["M1"]["evidence_text"]
    for bid in _committed_truth()["bids"].values()
    if bid["mandatory"]["M1"]["verdict"] == "FAIL" and bid["language"] == "en"
]


def make_settings(**overrides: Any) -> Settings:
    """Online-style settings with no waiting between retries and a short call timeout."""
    values: dict[str, Any] = {
        "offline": False,
        "retry_max_attempts": 3,
        "retry_initial_wait_s": 0.0,
        "retry_max_wait_s": 0.0,
        "llm_timeout_s": 5.0,
        "repair_max_attempts": 2,
        "cache_enabled": True,
        "breaker_failures": 3,
        "breaker_cooldown_s": 60.0,
    }
    values.update(overrides)
    return Settings(**values)


def provider(
    name: str,
    script: list[Any],
    *,
    model_id: str | None = None,
    settings: Settings | None = None,
    clock: Callable[[], float] | None = None,
) -> Provider:
    s = settings or make_settings()
    breaker = (
        CircuitBreaker(s.breaker_failures, s.breaker_cooldown_s, clock)
        if clock
        else CircuitBreaker(s.breaker_failures, s.breaker_cooldown_s)
    )
    return Provider(name, model_id or f"{name}-model", ScriptedChatModel(script=script), breaker)


def scripted(provider_: Provider) -> ScriptedChatModel:
    assert isinstance(provider_.model, ScriptedChatModel)
    return provider_.model


def make_runner(
    session: Session,
    providers: Sequence[Provider],
    settings: Settings | None = None,
    pii_guard: Callable[[str], Sequence[str]] | None = None,
) -> LlmRunner:
    s = settings or make_settings()
    return LlmRunner(
        s,
        ProviderChain(providers, s),
        recorder=SessionRecorder(session, TENDER, RUN),
        cache=ResponseCache(session, TENDER),
        pii_guard=pii_guard,
        tender_id=TENDER,
        run_id=RUN,
    )


def licence_prompt() -> PromptTemplate:
    return load_prompt("licence_check")


def licence_page(root: Path, truth: dict[str, Any], bid_id: str) -> tuple[str, int, dict[str, Any]]:
    """The trade-licence page of a synthetic bid: (text, page number, ground-truth M1 entry)."""
    bid = truth["bids"][bid_id]
    m1 = bid["mandatory"]["M1"]
    doc, _ = extract_document(
        (root / bid["file"]).read_bytes(), f"{bid_id}.pdf", DocumentRole.BID, "tnd_x", bid_id,
        Settings(),
    )
    page = doc.pages[m1["evidence_page"] - 1]
    return page.text, page.number, m1


def good_answer(text: str, number: int, licence_no: str) -> LicenceCheck:
    """A correct answer built from the page itself: quote = the line that has the number."""
    quote = next(line for line in text.splitlines() if licence_no in line)
    return LicenceCheck(
        licence_number=licence_no, expiry_date=EXPIRY_DATES[0], quote=quote, page=number
    )


def event_types(session: Session) -> list[str]:
    return [json.loads(e.payload)["event_type"] for e in audit.list_events(session, TENDER)]


def events(session: Session, kind: str) -> list[dict[str, Any]]:
    out = []
    for e in audit.list_events(session, TENDER):
        payload = json.loads(e.payload)
        if payload["event_type"] == kind:
            out.append(payload["data"])
    return out





def plumbing_answer() -> LicenceCheck:
    """A well-formed answer (real values from the ground truth) for call-plumbing tests."""
    return LicenceCheck(
        licence_number=LICENCE_NUMBERS[0], expiry_date=EXPIRY_DATES[0],
        quote=LICENCE_NUMBERS[0], page=1,
    )

"""Runner: validate/repair loop, cache, audit trail, metrics, PII guard (on synthetic pages)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select
from tests.unit.llm_support import (
    RUN,
    TENDER,
    events,
    good_answer,
    licence_page,
    licence_prompt,
    make_runner,
    make_settings,
    plumbing_answer,
    provider,
    scripted,
)

from tenderlens.core.errors import PiiLeakError
from tenderlens.core.models import DocumentRole
from tenderlens.core.steps.intake import extract_document
from tenderlens.llm.healthcheck import LicenceCheck, quote_is_on_page
from tenderlens.llm.runner import ResultStatus
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit
from tenderlens.store.db import LlmCacheRow, MetricRow

_REQUEST = httpx.Request("POST", "https://provider.invalid/v1/chat")


@pytest.fixture(scope="module")
def page(synthetic_full: Path, truth: dict[str, Any]) -> tuple[str, int, str]:
    """Licence page of demo bid A: (text, page number, licence number)."""
    text, number, m1 = licence_page(synthetic_full, truth, "bid_01")
    return text, number, m1["evidence_text"]


def _run(runner: Any, page: tuple[str, int, str], **kw: Any) -> Any:
    text, number, _ = page
    return runner.run(
        licence_prompt(), LicenceCheck, step="licence_check",
        trusted={"page_number": str(number)}, untrusted={"page_text": text},
        validators=[quote_is_on_page(text)], bid_id="bid_01", **kw,
    )


def _good(page: tuple[str, int, str]) -> LicenceCheck:
    return good_answer(*page)


def _bad_quote(page: tuple[str, int, str]) -> LicenceCheck:
    answer = _good(page)
    return answer.model_copy(update={"quote": "text that is not on this page at all"})


# ------------------------------------------------------------------ happy path and audit
def test_a_valid_answer_is_returned_and_fully_audited(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    prov = provider("gemini", [_good(page)], model_id="gemini-test")
    with Session(engine) as session:
        result = _run(make_runner(session, [prov]), page)
        session.commit()
        assert result.status is ResultStatus.OK and result.ok
        assert result.value == _good(page)
        assert (result.provider, result.model_id) == ("gemini", "gemini-test")
        assert (result.calls, result.repairs, result.retries, result.fallbacks) == (1, 0, 0, 0)
        assert result.prompt_id == "licence_check" and result.prompt_version == 1

        (call,) = events(session, "llm_call")
        assert call["prompt_id"] == "licence_check" and call["prompt_version"] == 1
        assert (call["provider"], call["model_id"]) == ("gemini", "gemini-test")
        assert call["input_hash"] == result.input_hash and call["output_hash"] == result.output_hash
        assert len(call["input_hash"]) == 64 and call["attempt"] == 1 and not call["cache_hit"]
        assert call["input_tokens"] >= 1 and call["output_tokens"] >= 1 and call["latency_s"] >= 0
        assert (call["run_id"], call["step"], call["bid_id"]) == (RUN, "licence_check", "bid_01")
        assert audit.verify_chain(session, TENDER).ok
        # the vendor's text is hashed, never stored in the audit trail
        blob = json.dumps([e.payload for e in audit.list_events(session, TENDER)])
        assert page[2] not in blob


def test_metrics_for_the_run_health_panel_are_recorded(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    with Session(engine) as session:
        _run(make_runner(session, [provider("gemini", [_good(page)])]), page)
        session.commit()
        names = {m.name for m in session.exec(select(MetricRow)).all()}
        assert {
            "llm_latency_s", "llm_input_tokens", "llm_output_tokens", "llm_cache_hit",
            "llm_retries", "llm_fallbacks", "llm_repairs", "llm_cost_usd", "llm_needs_review",
        } <= names


def test_retries_and_fallbacks_are_audited_and_counted(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    timeout = httpx.ReadTimeout("slow", request=_REQUEST)
    primary = provider("gemini", [timeout])
    backup = provider("openai", [_good(page)])
    with Session(engine) as session:
        result = _run(make_runner(session, [primary, backup]), page)
        session.commit()
        assert result.ok and result.provider == "openai"
        assert result.retries == 3 and result.fallbacks == 1  # 3 failed tries, then the backup
        assert [e["attempt"] for e in events(session, "llm_retry")] == [1, 2, 3]
        (fallback,) = events(session, "llm_fallback")
        assert fallback["to"] == "openai"
        assert events(session, "llm_call")[0]["provider"] == "openai"


def test_when_no_provider_can_answer_the_item_comes_back_for_review_not_as_an_exception(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    boom = RuntimeError("provider down")
    with Session(engine) as session:
        runner = make_runner(session, [provider("a", [boom]), provider("b", [boom])])
        result = _run(runner, page)
        session.commit()
        assert result.status is ResultStatus.NEEDS_REVIEW and result.value is None
        assert "no provider could answer" in result.errors[0]
        assert len(events(session, "llm_failed")) == 1
        assert events(session, "llm_call") == []


# ------------------------------------------------------------------ validate -> repair loop
def test_an_invalid_citation_is_repaired_with_the_error_and_the_previous_answer(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    prov = provider("gemini", [_bad_quote(page), _good(page)])
    with Session(engine) as session:
        result = _run(make_runner(session, [prov]), page)
        session.commit()
        assert result.ok and result.calls == 2 and result.repairs == 1
        first, second = scripted(prov).calls
        assert len(first) == 2 and len(second) == 4  # system, human + previous answer + repair
        assert second[2].type == "ai" and "not on this page" in str(second[2].content)
        assert "was not found on the page" in str(second[3].content)
        (failure,) = events(session, "validation_failure")
        assert failure["attempt"] == 1 and "not found on the page" in failure["errors"][0]
        assert [e["attempt"] for e in events(session, "llm_call")] == [1, 2]


def test_a_malformed_answer_is_repaired_too(engine: Engine, page: tuple[str, int, str]) -> None:
    prov = provider("gemini", ["I could not find it, sorry", _good(page)])
    with Session(engine) as session:
        result = _run(make_runner(session, [prov]), page)
        assert result.ok and result.repairs == 1
        assert "LicenceCheck format" in str(scripted(prov).calls[1][-1].content)


def test_two_repairs_are_allowed_and_a_third_failure_gives_up_visibly(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    recovers = provider("gemini", [_bad_quote(page), "not json", _good(page)])
    with Session(engine) as session:
        assert _run(make_runner(session, [recovers]), page).repairs == 2

    stubborn = provider("gemini", [_bad_quote(page)])
    with Session(engine) as session:
        result = _run(make_runner(session, [stubborn]), page)
        session.commit()
        assert result.status is ResultStatus.NEEDS_REVIEW
        assert result.calls == 3 and result.repairs == 2  # 1 try + 2 repairs, never more
        assert len(result.errors) == 3 and all("not found on the page" in e for e in result.errors)
        assert [e.split(":")[0] for e in result.errors] == ["attempt 1", "attempt 2", "attempt 3"]
        assert result.value is not None  # the last answer is kept so the officer can see it
        assert len(events(session, "validation_failure")) == 3
        assert len(events(session, "repair_exhausted")) == 1


def test_repair_attempts_come_from_configuration(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    settings = make_settings(repair_max_attempts=0)
    prov = provider("gemini", [_bad_quote(page), _good(page)], settings=settings)
    with Session(engine) as session:
        result = _run(make_runner(session, [prov], settings), page)
        assert result.status is ResultStatus.NEEDS_REVIEW and result.calls == 1


# ------------------------------------------------------------------ cache
def test_an_unchanged_call_is_served_from_the_cache_and_audited_as_a_hit(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    prov = provider("gemini", [_good(page)], model_id="gemini-test")
    with Session(engine) as session:
        runner = make_runner(session, [prov])
        first = _run(runner, page)
        second = _run(runner, page)
        session.commit()
        assert second.cache_hit and second.ok and second.calls == 0
        assert second.value == first.value and second.provider == "gemini"
        assert len(scripted(prov).calls) == 1  # the model was not called again
        calls = events(session, "llm_call")
        assert [c["cache_hit"] for c in calls] == [False, True]
        assert calls[0]["input_hash"] == calls[1]["input_hash"]
        assert session.exec(select(LlmCacheRow)).one().model_id == "gemini-test"


def test_a_change_in_prompt_version_model_input_or_config_is_a_cache_miss(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    answer = _good(page)
    with Session(engine) as session:
        base = provider("gemini", [answer], model_id="model-1")
        _run(make_runner(session, [base]), page)

        other_model = provider("gemini", [answer], model_id="model-2")
        assert not _run(make_runner(session, [other_model]), page).cache_hit

        changed_input = (page[0] + "\nadded line", page[1], page[2])
        assert not _run(make_runner(session, [base]), changed_input).cache_hit

        newer = replace(licence_prompt(), version=licence_prompt().version + 1)
        runner = make_runner(session, [base])
        assert not runner.run(
            newer, LicenceCheck, step="licence_check",
            trusted={"page_number": str(page[1])}, untrusted={"page_text": page[0]},
        ).cache_hit

        disabled = make_settings(cache_enabled=False)
        assert not _run(make_runner(session, [base], disabled), page).cache_hit


def test_only_valid_answers_are_cached(engine: Engine, page: tuple[str, int, str]) -> None:
    stubborn = provider("gemini", [_bad_quote(page)])
    with Session(engine) as session:
        runner = make_runner(session, [stubborn])
        assert not _run(runner, page).ok
        assert session.exec(select(LlmCacheRow)).first() is None
        calls_before = len(scripted(stubborn).calls)
        _run(runner, page)
        assert len(scripted(stubborn).calls) > calls_before  # called again, not served stale


def test_a_cache_row_that_no_longer_fits_the_schema_is_ignored(
    engine: Engine, page: tuple[str, int, str]
) -> None:
    prov = provider("gemini", [_good(page)])
    with Session(engine) as session:
        runner = make_runner(session, [prov])
        _run(runner, page)
        row = session.exec(select(LlmCacheRow)).one()
        row.output = '{"unexpected": true}'
        session.add(row)
        session.flush()
        again = _run(runner, page)
        assert not again.cache_hit and again.ok


# ------------------------------------------------------------------ PII guard
def test_a_prompt_that_still_contains_a_vault_value_is_refused_before_any_call(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any], tmp_path: Path
) -> None:
    from tenderlens.config import Settings

    bid = truth["bids"]["bid_01"]
    doc, _ = extract_document(
        (synthetic_full / bid["file"]).read_bytes(), "bid_01.pdf", DocumentRole.BID, "tnd_x",
        "bid_01", Settings(),
    )
    cover = doc.pages[0]  # name, email and mobile number of the signatory
    email = next(i["value"] for i in bid["pii"] if i["type"] == "EMAIL")
    prov = provider("gemini", [plumbing_answer()])
    with Session(engine) as session:
        vault = PiiVault(session, TENDER, Settings(data_dir=tmp_path))
        safe = vault.tokenise(cover.text)
        runner = make_runner(session, [prov], pii_guard=vault.leaks)
        prompt = licence_prompt()
        ok = runner.run(
            prompt, LicenceCheck, step="pii_test", trusted={"page_number": "1"},
            untrusted={"page_text": safe},
        )
        assert ok.status is ResultStatus.OK  # tokenised text passes the guard

        with pytest.raises(PiiLeakError) as caught:
            runner.run(
                prompt, LicenceCheck, step="pii_test", trusted={"page_number": "1"},
                untrusted={"page_text": cover.text},  # raw text with the real email
            )
        assert caught.value.context["tokens"]
        assert len(scripted(prov).calls) == 1  # only the safe call reached the model
        (blocked,) = events(session, "pii_leak_blocked")
        assert blocked["tokens"] == sorted(caught.value.context["tokens"])
        assert email not in json.dumps(blocked)


def test_a_repair_message_that_would_leak_pii_is_also_blocked(
    engine: Engine, synthetic_full: Path, truth: dict[str, Any], tmp_path: Path
) -> None:
    from tenderlens.config import Settings

    bid = truth["bids"]["bid_01"]
    doc, _ = extract_document(
        (synthetic_full / bid["file"]).read_bytes(), "bid_01.pdf", DocumentRole.BID, "tnd_x",
        "bid_01", Settings(),
    )
    cover = doc.pages[0]
    email = next(i["value"] for i in bid["pii"] if i["type"] == "EMAIL")
    prov = provider("gemini", [plumbing_answer()])
    with Session(engine) as session:
        vault = PiiVault(session, TENDER, Settings(data_dir=tmp_path))
        safe = vault.tokenise(cover.text)

        def careless_validator(answer: LicenceCheck) -> list[str]:
            return [f"please do not answer with {email}"]  # puts a real value in the repair text

        runner = make_runner(session, [prov], pii_guard=vault.leaks)
        with pytest.raises(PiiLeakError):
            runner.run(
                licence_prompt(), LicenceCheck, step="pii_test", trusted={"page_number": "1"},
                untrusted={"page_text": safe}, validators=[careless_validator],
            )
        assert len(scripted(prov).calls) == 1  # the repair prompt was never sent


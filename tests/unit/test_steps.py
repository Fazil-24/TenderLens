"""Criteria, compliance and scoring steps with scripted providers (the model's answers vary,
the code around them must not)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session
from tests.unit.llm_support import make_runner, make_settings, provider, scripted

from tenderlens.config import Settings
from tenderlens.core.errors import FatalError
from tenderlens.core.models import (
    CriteriaSet,
    Document,
    DocumentRole,
    FindingStatus,
    PageFlag,
    Verdict,
    VerificationStatus,
)
from tenderlens.core.steps.compliance import check_compliance
from tenderlens.core.steps.criteria import build_criteria, document_text, to_criteria_set
from tenderlens.core.steps.intake import IntakeStats, extract_document
from tenderlens.core.steps.offline import offline_compliance, offline_criteria, offline_score
from tenderlens.core.steps.schemas import (
    CitationOut,
    ComplianceAnswer,
    CriteriaDraft,
    ScoreAnswer,
)
from tenderlens.core.steps.scoring import score_bid
from tenderlens.llm.prompting import load_prompt

Extractions = dict[str, tuple[Document, IntakeStats]]
_REQUEST = httpx.Request("POST", "https://provider.invalid/v1/chat")


@pytest.fixture(scope="module")
def rfp(synthetic_full: Path) -> Document:
    doc, _ = extract_document(
        (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf", DocumentRole.RFP, "tnd_steps", None,
        Settings(),
    )
    return doc


@pytest.fixture(scope="module")
def draft(rfp: Document) -> CriteriaDraft:
    """A correct criteria draft, read from the RFP by the offline rules (not typed in by hand)."""
    messages = load_prompt("criteria_extract").render(untrusted={"rfp_text": document_text(rfp)})
    return offline_criteria(messages)


@pytest.fixture(scope="module")
def criteria(rfp: Document, draft: CriteriaDraft) -> CriteriaSet:
    return to_criteria_set(draft, rfp, "tnd_steps", Settings())


# ------------------------------------------------------------------ criteria
def test_the_criteria_draft_read_from_the_rfp_matches_the_ground_truth(
    draft: CriteriaDraft, truth: dict[str, Any]
) -> None:
    rfp_truth = truth["rfp"]
    assert [m.id for m in draft.mandatory] == [m["id"] for m in rfp_truth["mandatory"]]
    assert {c.id: (c.weight, c.max_score) for c in draft.weighted} == {
        c["id"]: (c["weight"], c["max_score"]) for c in rfp_truth["weighted"]
    }
    assert draft.bid_deadline == rfp_truth["deadline"]
    assert all(c.scoring_guidance for c in draft.weighted)


def test_a_valid_draft_becomes_a_verified_versioned_criteria_set(
    engine: Engine, rfp: Document, draft: CriteriaDraft
) -> None:
    prov = provider("gemini", [draft])
    with Session(engine) as session:
        built, result = build_criteria(make_runner(session, [prov]), rfp, "tnd_steps", Settings())
    assert result.ok and result.repairs == 0 and built.version == 1
    assert built.bid_deadline == date(2026, 11, 15)
    assert sum(c.weight for c in built.weighted) == 100
    sources = [m.source for m in built.mandatory] + [c.source for c in built.weighted]
    assert all(s.verification is VerificationStatus.VERIFIED for s in sources)


def test_wrong_weights_are_repaired_with_a_message_that_names_the_total(
    engine: Engine, rfp: Document, draft: CriteriaDraft
) -> None:
    bad = draft.model_copy(
        update={"weighted": [draft.weighted[0].model_copy(update={"weight": 25}), *draft.weighted[1:]]}
    )
    prov = provider("gemini", [bad, draft])
    with Session(engine) as session:
        built, result = build_criteria(make_runner(session, [prov]), rfp, "tnd_steps", Settings())
    assert result.repairs == 1 and sum(c.weight for c in built.weighted) == 100
    repair = str(scripted(prov).calls[1][-1].content)
    assert "add up to 105" in repair and "exactly 100" in repair


def test_a_source_quote_that_is_not_in_the_rfp_is_repaired(
    engine: Engine, rfp: Document, draft: CriteriaDraft, digital_extractions: Extractions
) -> None:
    from_a_bid = digital_extractions["bid_01"][0].pages[3].text.splitlines()[5]  # not RFP text
    made_up = draft.mandatory[0].model_copy(
        update={"source": CitationOut(quote=from_a_bid, page=3)}
    )
    bad = draft.model_copy(update={"mandatory": [made_up, *draft.mandatory[1:]]})
    prov = provider("gemini", [bad, draft])
    with Session(engine) as session:
        _, result = build_criteria(make_runner(session, [prov]), rfp, "tnd_steps", Settings())
    assert result.repairs == 1
    assert "source of M1" in str(scripted(prov).calls[1][-1].content)


def test_duplicate_ids_and_a_malformed_deadline_are_reported(
    engine: Engine, rfp: Document, draft: CriteriaDraft
) -> None:
    bad = draft.model_copy(
        update={
            "bid_deadline": "15/11/2026",
            "mandatory": [draft.mandatory[0], draft.mandatory[0], *draft.mandatory[2:]],
        }
    )
    prov = provider("gemini", [bad, draft])
    with Session(engine) as session:
        build_criteria(make_runner(session, [prov]), rfp, "tnd_steps", Settings())
    repair = str(scripted(prov).calls[1][-1].content)
    assert "ids must be unique" in repair and "not a date in yyyy-mm-dd" in repair


def test_a_model_that_cannot_produce_valid_criteria_stops_the_run(
    engine: Engine, rfp: Document, draft: CriteriaDraft
) -> None:
    bad = draft.model_copy(update={"weighted": draft.weighted[:3]})  # weights add up to 50
    prov = provider("gemini", [bad])
    with Session(engine) as session, pytest.raises(FatalError, match="could not be extracted"):
        build_criteria(make_runner(session, [prov]), rfp, "tnd_steps", Settings())
    assert len(scripted(prov).calls) == 3  # first try and two repairs


def test_the_rfp_prompt_carries_page_labels_inside_the_data_block(
    rfp: Document, draft: CriteriaDraft
) -> None:
    system, human = load_prompt("criteria_extract").render(
        untrusted={"rfp_text": document_text(rfp)}
    )
    assert "[Page 3]" in str(human.content) and "[Page 3]" not in str(system.content)


# ------------------------------------------------------------------ compliance
def _bid(docs: Extractions, bid_id: str) -> Document:
    return docs[bid_id][0]


def _answer(verdict: Verdict, doc: Document, page: int, confidence: float = 0.9) -> ComplianceAnswer:
    """An answer that quotes a real line of the given page."""
    line = max((ln for ln in doc.pages[page - 1].text.splitlines() if len(ln) > 25), key=len)
    evidence = [] if verdict is Verdict.NOT_FOUND else [CitationOut(quote=line, page=page)]
    return ComplianceAnswer(verdict=verdict, evidence=evidence, confidence=confidence,
                            rationale="because of the quoted line")


def _compliance(
    session: Session, prov: Any, doc: Document, criteria: CriteriaSet, settings: Settings | None = None
) -> Any:
    s = settings or make_settings()
    return check_compliance(make_runner(session, [prov], s), doc, criteria, s, "tnd_steps", "bid_01")


def test_a_cited_and_verified_verdict_is_auto_accepted(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_page"]
    prov = provider("gemini", [_answer(Verdict.PASS, doc, page)])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert len(out.findings) == 4 and out.whole_bid_searches == 0
    first = out.findings[0]
    assert first.item_id == "M1" and first.verdict is Verdict.PASS
    assert first.status is FindingStatus.AUTO_ACCEPTED and first.review_reasons == []
    assert first.evidence[0].verification is VerificationStatus.VERIFIED
    assert first.evidence[0].page == page and first.confidence == 0.9


def test_each_prompt_shows_only_the_most_relevant_pages_and_the_deadline(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    prov = provider("gemini", [_answer(Verdict.PASS, doc, 4)])
    with Session(engine) as session:
        _compliance(session, prov, doc, criteria)
    _, human = scripted(prov).calls[0]
    text = str(human.content)
    assert "Bid submission deadline: 2026-11-15" in text
    assert "Search scope: the most relevant pages of the bid" in text
    assert text.count("[Page ") <= Settings().retrieval_top_k
    assert "Trade Licence" in text and "[Page 4 |" in text
    assert "Requirement M1: Valid trade licence" in text


def test_not_found_is_only_accepted_after_the_whole_bid_was_searched(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_02")
    appendix = truth["bids"]["bid_02"]["mandatory"]["M2"]["evidence_page"]
    not_found = _answer(Verdict.NOT_FOUND, doc, appendix)
    found = _answer(Verdict.PASS, doc, appendix)
    # M1 asked first (PASS), then M2: not found on the retrieved pages, found on the full pass
    prov = provider(
        "gemini", [_answer(Verdict.PASS, doc, 4), not_found, found, _answer(Verdict.PASS, doc, 5),
                   _answer(Verdict.PASS, doc, 6)],
    )
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert out.whole_bid_searches == 1
    m2 = next(f for f in out.findings if f.item_id == "M2")
    assert m2.verdict is Verdict.PASS and m2.evidence[0].page == appendix
    calls = scripted(prov).calls
    first_pass, second_pass = str(calls[1][1].content), str(calls[2][1].content)
    assert "the most relevant pages" in first_pass
    assert "the whole bid (every page)" in second_pass
    assert second_pass.count("[Page ") == len(doc.pages)  # every page was shown


def test_not_found_after_a_whole_bid_search_stands(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    prov = provider("gemini", [_answer(Verdict.NOT_FOUND, doc, 4)])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert out.whole_bid_searches == 4  # every item was searched on all pages before giving up
    assert all(f.verdict is Verdict.NOT_FOUND for f in out.findings)
    assert all(f.status is FindingStatus.AUTO_ACCEPTED for f in out.findings)


def test_an_unverified_quote_gets_one_repair_with_a_hint_then_goes_to_review(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    good = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_page"]
    wrong_page = _answer(Verdict.PASS, doc, good).model_copy(
        update={"evidence": [CitationOut(quote=_answer(Verdict.PASS, doc, good).evidence[0].quote,
                                         page=good + 1)]}
    )
    prov = provider("gemini", [wrong_page, _answer(Verdict.PASS, doc, good)])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    m1 = out.findings[0]
    assert out.results[0].repairs == 1 and m1.status is FindingStatus.AUTO_ACCEPTED
    assert f"appears on page {good}" in str(scripted(prov).calls[1][-1].content)

    stubborn = provider("gemini", [wrong_page])
    with Session(engine) as session:
        out = _compliance(session, stubborn, doc, criteria)
    m1 = out.findings[0]
    assert m1.status is FindingStatus.NEEDS_REVIEW
    assert m1.evidence[0].verification is VerificationStatus.UNVERIFIED  # never shown as fact
    assert "no valid answer from the model" in m1.review_reasons[0]
    assert out.results[0].calls == 2  # citation_repair_attempts = 1: first try + one repair


def test_low_confidence_and_a_flagged_page_send_a_verdict_to_review(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_page"]
    unsure = provider("gemini", [_answer(Verdict.PASS, doc, page, confidence=0.4)])
    with Session(engine) as session:
        first = _compliance(session, unsure, doc, criteria).findings[0]
    assert first.status is FindingStatus.NEEDS_REVIEW and "below the threshold" in first.review_reasons[0]

    flagged = doc.model_copy(deep=True)
    flagged.pages[page - 1].flags = [PageFlag.SUSPECTED_INJECTION]
    sure = provider("gemini", [_answer(Verdict.PASS, flagged, page)])
    with Session(engine) as session:
        first = _compliance(session, sure, flagged, criteria).findings[0]
    assert first.status is FindingStatus.NEEDS_REVIEW
    assert any("suspected prompt injection" in r for r in first.review_reasons)
    assert "WARNING: suspected prompt injection" in str(scripted(sure).calls[0][1].content)


def test_not_found_with_quotes_and_pass_without_quotes_are_repaired(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_page"]
    quoted_not_found = _answer(Verdict.PASS, doc, page).model_copy(update={"verdict": Verdict.NOT_FOUND})
    bare_pass = _answer(Verdict.NOT_FOUND, doc, page).model_copy(update={"verdict": Verdict.PASS})
    for bad, expected in ((quoted_not_found, "must not cite evidence"), (bare_pass, "need at least one quote")):
        prov = provider("gemini", [bad, _answer(Verdict.PASS, doc, page)])
        with Session(engine) as session:
            out = _compliance(session, prov, doc, criteria)
        assert out.results[0].repairs == 1
        assert expected in str(scripted(prov).calls[1][-1].content)


def test_a_provider_outage_leaves_items_for_review_not_missing(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    prov = provider("gemini", [RuntimeError("provider is down")])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert len(out.findings) == 4
    for finding in out.findings:
        assert finding.verdict is None and finding.status is FindingStatus.NEEDS_REVIEW
        assert "no provider could answer" in finding.review_reasons[0]


# ------------------------------------------------------------------ scoring
def _score(score: int, doc: Document, page: int, confidence: float = 0.9) -> ScoreAnswer:
    line = max((ln for ln in doc.pages[page - 1].text.splitlines() if len(ln) > 25), key=len)
    return ScoreAnswer(
        score=score, evidence=[CitationOut(quote=line, page=page)] if score else [],
        strengths=["specific"], gaps=["none"], confidence=confidence,
    )


def _scoring(session: Session, prov: Any, doc: Document, criteria: CriteriaSet) -> Any:
    s = make_settings()
    return score_bid(make_runner(session, [prov], s), doc, criteria, s, "tnd_steps", "bid_01")


def test_one_score_per_criterion_with_verified_evidence(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["scores"]["T1"]["page"]
    prov = provider("gemini", [_score(9, doc, page)])
    with Session(engine) as session:
        out = _scoring(session, prov, doc, criteria)
    assert [f.criterion_id for f in out.findings] == [c.id for c in criteria.weighted]
    first = out.findings[0]
    assert first.score == 9 and first.max_score == 10 and first.status is FindingStatus.AUTO_ACCEPTED
    assert first.evidence[0].verification is VerificationStatus.VERIFIED
    human = str(scripted(prov).calls[0][1].content)
    assert "Maximum score: 10" in human and "RFP scoring guidance:" in human


def test_a_score_above_the_maximum_is_repaired_and_never_recorded_if_it_persists(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["scores"]["T1"]["page"]
    prov = provider("gemini", [_score(15, doc, page), _score(8, doc, page)])
    with Session(engine) as session:
        first = _scoring(session, prov, doc, criteria).findings[0]
    assert first.score == 8 and "above the maximum of 10" in str(scripted(prov).calls[1][-1].content)

    stubborn = provider("gemini", [_score(15, doc, page)])
    with Session(engine) as session:
        first = _scoring(session, stubborn, doc, criteria).findings[0]
    assert first.score is None and first.status is FindingStatus.NEEDS_REVIEW


def test_a_positive_score_without_evidence_is_repaired_but_zero_needs_none(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["scores"]["T1"]["page"]
    bare = _score(6, doc, page).model_copy(update={"evidence": []})
    prov = provider("gemini", [bare, _score(6, doc, page)])
    with Session(engine) as session:
        _scoring(session, prov, doc, criteria)
    assert "needs 1 to 3 quotes" in str(scripted(prov).calls[1][-1].content)

    zero = provider("gemini", [_score(0, doc, page)])
    with Session(engine) as session:
        out = _scoring(session, zero, doc, criteria)
    assert all(f.score == 0 and f.status is FindingStatus.AUTO_ACCEPTED for f in out.findings)


def test_a_score_whose_quote_is_not_on_the_page_goes_to_review(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _bid(digital_extractions, "bid_01")
    page = truth["bids"]["bid_01"]["scores"]["T1"]["page"]
    wrong = _score(9, doc, page)
    wrong = wrong.model_copy(update={"evidence": [CitationOut(quote=wrong.evidence[0].quote, page=1)]})
    prov = provider("gemini", [wrong])
    with Session(engine) as session:
        first = _scoring(session, prov, doc, criteria).findings[0]
    assert first.status is FindingStatus.NEEDS_REVIEW
    assert first.evidence[0].verification is VerificationStatus.UNVERIFIED


def test_the_offline_responders_produce_answers_that_pass_the_same_validators(
    digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    """Offline answers go through the real validators; they must not be exempt from them."""
    from tenderlens.core.retrieval import SectionIndex, format_passages

    doc = _bid(digital_extractions, "bid_01")
    index = SectionIndex(doc)
    item = criteria.mandatory[0]
    human = load_prompt("compliance_check").render(
        {"requirement_id": item.id, "requirement_name": item.name,
         "requirement_text": item.description, "bid_deadline": "2026-11-15", "scope": "x"},
        {"bid_text": format_passages(index.passages)},
    )
    assert offline_compliance(human).verdict is Verdict.PASS
    crit = criteria.weighted[0]
    scoring = load_prompt("score_criterion").render(
        {"criterion_id": crit.id, "criterion_name": crit.name,
         "criterion_description": crit.description, "scoring_guidance": crit.scoring_guidance,
         "max_score": "10"},
        {"bid_text": format_passages(index.passages)},
    )
    assert 0 <= offline_score(scoring).score <= 10


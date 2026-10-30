"""Risk reviewer and memo steps with scripted providers (the model's answers vary, the code
around them must not): fact checking, repair, rule risks, award-language guard, template fallback.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from docx import Document as WordDocument
from sqlalchemy import Engine
from sqlmodel import Session
from tests.unit.llm_support import make_runner, make_settings, provider, scripted

from tenderlens.config import Settings
from tenderlens.core.models import (
    CriteriaSet,
    Document,
    DocumentRole,
    FindingStatus,
    PageFlag,
    PageSource,
    RiskFlag,
    RiskSource,
    RiskType,
    Severity,
)
from tenderlens.core.steps.criteria import document_text, to_criteria_set
from tenderlens.core.steps.intake import IntakeStats, extract_document
from tenderlens.core.steps.memo import (
    REMOVED,
    Memo,
    RiskRowOut,
    apply_guard,
    assemble_memo,
    draft_narrative,
    export_docx,
    facts_text,
    render_text,
    template_summary,
)
from tenderlens.core.steps.offline import (
    offline_bid_facts,
    offline_criteria,
    offline_memo,
    offline_risk,
)
from tenderlens.core.steps.risk import review_bid, rule_risks
from tenderlens.core.steps.schemas import (
    BidFacts,
    BidNote,
    CitationOut,
    MemoNarrative,
    RiskAnswer,
    RiskItem,
)
from tenderlens.core.verify.award import award_language
from tenderlens.llm.prompting import load_prompt
from tenderlens.store import repo

Extractions = dict[str, tuple[Document, IntakeStats]]
TENDER = "tnd_risk"


@pytest.fixture(scope="module")
def criteria(synthetic_full: Path) -> CriteriaSet:
    rfp, _ = extract_document(
        (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf", DocumentRole.RFP, TENDER, None,
        Settings(),
    )
    messages = load_prompt("criteria_extract").render(untrusted={"rfp_text": document_text(rfp)})
    return to_criteria_set(offline_criteria(messages), rfp, TENDER, Settings())


def _doc(extractions: Extractions, bid_id: str) -> Document:
    return extractions[bid_id][0]


def _facts(doc: Document) -> BidFacts:
    prompt = load_prompt("bid_facts").render(untrusted={"bid_text": document_text(doc)})
    return offline_bid_facts(prompt)


def _risks(doc: Document) -> RiskAnswer:
    prompt = load_prompt("risk_review").render(untrusted={"bid_text": document_text(doc)})
    return offline_risk(prompt)


def _review(session: Session, provs: list[Any], doc: Document, criteria: CriteriaSet, bid: str) -> Any:
    s = make_settings()
    return review_bid(make_runner(session, provs, s), doc, criteria, [], s, TENDER, bid)


# ------------------------------------------------------------------ facts
def test_a_number_that_is_not_on_the_price_page_is_repaired_before_any_arithmetic(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_21")  # planted: a line total that is not quantity x price
    good = _facts(doc)
    bad = good.model_copy(deep=True)
    bad.price_lines[0].unit_price += 1  # a mis-transcribed figure, not on the page
    prov = provider("gemini", [bad, good, _risks(doc)])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_21")
    assert out.facts == good and out.errors == []
    assert "does not appear on page" in str(scripted(prov).calls[1][-1].content)
    assert [r for r in out.risks if r.type is RiskType.ARITHMETIC_ERROR]  # the real error is found


def test_facts_the_model_cannot_get_right_leave_a_visible_gap_not_a_guess(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_21")
    bad = _facts(doc).model_copy(deep=True)
    bad.stated_total = 1.0
    prov = provider("gemini", [bad, bad, bad, _risks(doc)])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_21")
    assert out.facts is None
    assert out.errors and out.errors[0].startswith("price and date extraction")
    assert not [r for r in out.risks if r.type is RiskType.ARITHMETIC_ERROR]


# ------------------------------------------------------------------ rule risks
def test_an_expired_document_is_a_verified_rule_risk(
    digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = _doc(digital_extractions, "bid_05")
    risks = rule_risks(doc, criteria, _facts(doc), [], Settings(), TENDER, "bid_05")
    (expired,) = [r for r in risks if r.type is RiskType.EXPIRED_DOCUMENT]
    planted = next(r for r in truth["bids"]["bid_05"]["risks"] if r["type"] == "EXPIRED_DOCUMENT")
    assert planted["text"] in expired.description
    assert str(criteria.bid_deadline) in expired.description
    assert expired.source is RiskSource.RULE and expired.severity is Severity.HIGH
    assert expired.evidence[0].page == planted["pages"][0]
    assert expired.status is FindingStatus.AUTO_ACCEPTED


def test_a_document_valid_after_the_deadline_is_no_risk(
    digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_12")
    assert rule_risks(doc, criteria, _facts(doc), [], Settings(), TENDER, "bid_12") == []


def test_evidence_on_a_scanned_or_flagged_page_sends_a_rule_risk_to_review(
    digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_05")
    page = next(p for p in doc.pages if "TL-" in p.text)
    scanned = page.model_copy(update={"source": PageSource.OCR, "flags": [PageFlag.LOW_CONFIDENCE]})
    pages = [scanned if p.number == page.number else p for p in doc.pages]
    shaky = doc.model_copy(update={"pages": pages})
    (expired,) = [
        r for r in rule_risks(shaky, criteria, _facts(shaky), [], Settings(), TENDER, "bid_05")
        if r.type is RiskType.EXPIRED_DOCUMENT
    ]
    assert expired.status is FindingStatus.NEEDS_REVIEW
    assert any("scanned (OCR)" in r for r in expired.review_reasons)
    assert any("low-confidence" in r for r in expired.review_reasons)


# ------------------------------------------------------------------ model risks
def _contradiction(
    doc: Document, *, quotes: int = 2, description: str = "Two durations are given."
) -> RiskAnswer:
    item = next(r for r in _risks(doc).risks if r.type == "CONTRADICTION")
    return RiskAnswer(
        risks=[
            RiskItem(
                type="CONTRADICTION", severity="MEDIUM", description=description,
                evidence=item.evidence[:quotes],
            )
        ]
    )


def test_a_contradiction_needs_quotes_from_two_places(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_20")
    prov = provider("gemini", [_facts(doc), _contradiction(doc, quotes=1), _contradiction(doc)])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_20")
    assert "needs quotes from two places" in str(scripted(prov).calls[2][-1].content)
    (found,) = [r for r in out.risks if r.type is RiskType.CONTRADICTION]
    assert found.source is RiskSource.LLM and found.status is FindingStatus.NEEDS_REVIEW
    assert len({e.page for e in found.evidence}) == 2


def test_award_language_in_a_risk_description_is_repaired(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_20")
    biased = _contradiction(doc, description="Two durations, so we recommend rejecting this bid.")
    prov = provider("gemini", [_facts(doc), biased, _contradiction(doc)])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_20")
    assert "never ranks bids or recommends an award" in str(scripted(prov).calls[2][-1].content)
    assert not any("recommend" in r.description for r in out.risks)


def test_a_model_that_keeps_writing_award_language_loses_its_risks_but_not_the_rule_risks(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_05")
    other = _doc(digital_extractions, "bid_20")
    biased = _contradiction(other, description="This bid should be rejected.")
    prov = provider("gemini", [_facts(doc), biased])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_05")
    assert any(e.startswith("contradiction and vagueness review") for e in out.errors)
    assert {r.type for r in out.risks} == {RiskType.EXPIRED_DOCUMENT}


def test_a_quote_that_is_not_in_the_bid_is_sent_back_and_never_stored_unverified(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = _doc(digital_extractions, "bid_20")
    answer = _contradiction(doc)
    answer.risks[0].evidence[0] = CitationOut(quote="We will deliver in nine days.", page=2)
    prov = provider("gemini", [_facts(doc), answer, _contradiction(doc)])
    with Session(engine) as session:
        out = _review(session, [prov], doc, criteria, "bid_20")
    assert scripted(prov).calls[2]  # the repair call happened
    (found,) = [r for r in out.risks if r.type is RiskType.CONTRADICTION]
    assert all(e.verification.value != "UNVERIFIED" for e in found.evidence)
    assert "nine days" not in " ".join(e.quote for e in found.evidence)


# ------------------------------------------------------------------ memo
@pytest.fixture
def memo(criteria: CriteriaSet) -> Memo:
    return assemble_memo(
        run_id="run_test", tender_id=TENDER, tender_name="Contact centre", criteria=criteria,
        bid_ids=["bid_12", "bid_05"],  # deliberately not in id order
        compliance=[], scores=[], risks=[], prices={"bid_12": 100.0, "bid_05": 250.0},
        incomplete={"bid_05": ["risk review: the provider was unavailable"]}, settings=Settings(),
    )


def _narrative(summary: str, notes: dict[str, str] | None = None) -> MemoNarrative:
    return MemoNarrative(
        summary=summary, bid_notes=[BidNote(bid_id=b, note=n) for b, n in (notes or {}).items()]
    )


def test_the_memo_orders_bids_by_id_and_flags_missing_findings(memo: Memo) -> None:
    assert [r.bid_id for r in memo.compliance] == ["bid_05", "bid_12"]
    assert [r.bid_id for r in memo.prices] == ["bid_05", "bid_12"]  # not by price either
    assert memo.review_items and memo.review_items[0].reasons == ["no finding"]
    assert memo.incomplete == ["bid_05: risk review: the provider was unavailable"]


def test_a_clean_narrative_is_used(engine: Engine, memo: Memo) -> None:
    good = _narrative("Two bids were evaluated.", {"bid_05": "Four items need review."})
    prov = provider("gemini", [good])
    with Session(engine) as session:
        result = draft_narrative(make_runner(session, [prov]), memo, make_settings())
    assert result.ok and memo.summary_source == "MODEL"
    assert memo.summary == "Two bids were evaluated."
    assert memo.bid_notes == {"bid_05": "Four items need review."}
    assert "bid_12" in str(scripted(prov).calls[0][1].content)  # the facts reached the model


@pytest.mark.parametrize(
    "bad",
    [
        "We recommend bid_12.",
        "bid_12 is the best bid and bid_05 is ranked second.",
        "نوصي بالعرض الأول",
    ],
)
def test_award_language_in_the_narrative_is_repaired(engine: Engine, memo: Memo, bad: str) -> None:
    prov = provider("gemini", [_narrative(bad), _narrative("Two bids were evaluated.")])
    with Session(engine) as session:
        draft_narrative(make_runner(session, [prov]), memo, make_settings())
    assert "never ranks bids or recommends an award" in str(scripted(prov).calls[1][-1].content)
    assert memo.summary == "Two bids were evaluated." and memo.summary_source == "MODEL"


def test_the_offline_narrative_is_clean_and_covers_every_bid(memo: Memo) -> None:
    prompt = load_prompt("memo_summary").render(
        trusted={"tender_name": memo.tender_name}, untrusted={"facts": facts_text(memo)}
    )
    out = offline_memo(prompt)
    assert award_language(out.summary) == []
    assert [n.bid_id for n in out.bid_notes] == ["bid_05", "bid_12"]
    assert all(award_language(n.note) == [] for n in out.bid_notes)


def test_a_note_about_an_unknown_bid_is_repaired(engine: Engine, memo: Memo) -> None:
    wrong = _narrative("Two bids.", {"bid_99": "Something."})
    prov = provider("gemini", [wrong, _narrative("Two bids.", {"bid_12": "Fine."})])
    with Session(engine) as session:
        draft_narrative(make_runner(session, [prov]), memo, make_settings())
    assert "bid_99" in str(scripted(prov).calls[1][-1].content)
    assert list(memo.bid_notes) == ["bid_12"]


def test_when_the_model_cannot_write_clean_text_code_writes_the_summary(
    engine: Engine, memo: Memo
) -> None:
    prov = provider("gemini", [_narrative("The winner is bid_12.")])
    with Session(engine) as session:
        result = draft_narrative(make_runner(session, [prov]), memo, make_settings())
    assert not result.ok
    assert memo.summary_source == "TEMPLATE" and memo.summary == template_summary(memo)
    assert any("template summary" in n for n in memo.incomplete)
    assert render_text(apply_guard(memo)).count(REMOVED) == 0  # the template itself is clean


def test_the_final_guard_removes_award_language_that_reached_the_memo(memo: Memo) -> None:
    memo.summary = "bid_12 should be awarded the contract."
    memo.bid_notes = {"bid_05": "This is the preferred bid."}
    memo.risks.append(
        RiskRowOut(
            bid_id="bid_05", type="CONTRADICTION", severity="LOW", source="LLM",
            status="NEEDS_REVIEW", pages=[2], description="We recommend rejecting it.",
        )
    )
    apply_guard(memo)
    assert memo.summary == REMOVED and memo.bid_notes["bid_05"] == REMOVED
    assert memo.risks[0].description == REMOVED and len(memo.guard_notes) == 3


def test_the_docx_restores_pii_tokens_only_in_the_exported_file(memo: Memo, tmp_path: Path) -> None:
    memo.summary = "Contact <PERSON_1> about the missing items."
    path = export_docx(
        memo, tmp_path / "m.docx", rehydrate=lambda s: s.replace("<PERSON_1>", "the officer")
    )
    document = WordDocument(str(path))
    text = "\n".join(p.text for p in document.paragraphs)
    assert "the officer" in text and "<PERSON_1>" not in text
    assert "<PERSON_1>" in memo.summary  # the stored memo stays tokenised
    assert "run_test" in document.sections[0].footer.paragraphs[0].text


# ------------------------------------------------------------------ stored risks
def _flag(kind: RiskType, status: FindingStatus, text: str) -> RiskFlag:
    return RiskFlag(
        tender_id=TENDER, bid_id="b1", type=kind, severity=Severity.LOW, description=text,
        source=RiskSource.RULE, status=status,
    )


def test_a_rerun_replaces_unreviewed_risks_and_keeps_reviewed_and_injection_ones(
    engine: Engine,
) -> None:
    with Session(engine) as session:
        repo.save_risk(session, _flag(RiskType.SUSPECTED_INJECTION, FindingStatus.NEEDS_REVIEW, "inj"))
        repo.save_risk(session, _flag(RiskType.EXPIRED_DOCUMENT, FindingStatus.APPROVED, "kept"))
        repo.save_risk(session, _flag(RiskType.ARITHMETIC_ERROR, FindingStatus.AUTO_ACCEPTED, "old"))
        repo.replace_risks(
            session, TENDER, "b1",
            [
                _flag(RiskType.EXPIRED_DOCUMENT, FindingStatus.AUTO_ACCEPTED, "kept"),  # duplicate
                _flag(RiskType.ARITHMETIC_ERROR, FindingStatus.AUTO_ACCEPTED, "new"),
            ],
        )
        stored = sorted((r.type.value, r.description) for r in repo.list_risks(session, TENDER, "b1"))
    assert stored == [
        ("ARITHMETIC_ERROR", "new"), ("EXPIRED_DOCUMENT", "kept"), ("SUSPECTED_INJECTION", "inj"),
    ]

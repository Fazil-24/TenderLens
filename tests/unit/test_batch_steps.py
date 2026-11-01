"""Batched judgments (`batch_judgments`): one call per bid for all requirements and one for all
criteria, with the same validation, verification and routing as the per-item path.

Inputs are the generator's bids; the scripted answers are built from the stand-in's answers for
those bids, so a 'good' answer is a real one and each test breaks one thing in it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session
from tests.unit.llm_support import make_runner, make_settings, provider, scripted

from tenderlens.config import Settings
from tenderlens.core.models import CriteriaSet, Document, DocumentRole, FindingStatus
from tenderlens.core.pipeline import prompts_used, run_evaluation
from tenderlens.core.steps.compliance import check_compliance, requirements_text
from tenderlens.core.steps.criteria import document_text, to_criteria_set
from tenderlens.core.steps.intake import IntakeStats, extract_document, ingest_document
from tenderlens.core.steps.offline import (
    offline_compliance_batch,
    offline_criteria,
    offline_score_batch,
)
from tenderlens.core.steps.schemas import ComplianceBatch, ScoreBatch
from tenderlens.core.steps.scoring import criteria_text, score_bid
from tenderlens.llm.prompting import load_prompt
from tenderlens.store import repo
from tenderlens.store.db import init_db, make_engine, session_scope

Extractions = dict[str, tuple[Document, IntakeStats]]
TENDER = "tnd_batch"


@pytest.fixture(scope="module")
def criteria(synthetic_full: Path) -> CriteriaSet:
    rfp, _ = extract_document(
        (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf", DocumentRole.RFP, TENDER, None,
        Settings(),
    )
    messages = load_prompt("criteria_extract").render(untrusted={"rfp_text": document_text(rfp)})
    return to_criteria_set(offline_criteria(messages), rfp, TENDER, Settings())


def _settings(**kw: Any) -> Settings:
    return make_settings(batch_judgments=True, **kw)


def _good_compliance(doc: Document, criteria: CriteriaSet) -> ComplianceBatch:
    prompt = load_prompt("compliance_batch").render(
        trusted={"bid_deadline": "2026-11-15", "requirements": requirements_text(criteria)},
        untrusted={"bid_text": document_text(doc)},
    )
    return offline_compliance_batch(prompt)


def _good_scores(doc: Document, criteria: CriteriaSet) -> ScoreBatch:
    prompt = load_prompt("score_batch").render(
        trusted={"criteria": criteria_text(criteria)}, untrusted={"bid_text": document_text(doc)}
    )
    return offline_score_batch(prompt)


def _compliance(session: Session, prov: Any, doc: Document, criteria: CriteriaSet) -> Any:
    s = _settings()
    return check_compliance(make_runner(session, [prov], s), doc, criteria, s, TENDER, "bid_01")


def _scoring(session: Session, prov: Any, doc: Document, criteria: CriteriaSet) -> Any:
    s = _settings()
    return score_bid(make_runner(session, [prov], s), doc, criteria, s, TENDER, "bid_01")


# ------------------------------------------------------------------ the happy path
def test_one_call_gives_a_verified_finding_for_every_requirement_and_criterion(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    doc = digital_extractions["bid_01"][0]
    comp, scor = provider("gemini", [_good_compliance(doc, criteria)]), provider("gemini", [_good_scores(doc, criteria)])
    with Session(engine) as session:
        c = _compliance(session, comp, doc, criteria)
        s = _scoring(session, scor, doc, criteria)
    assert len(scripted(comp).calls) == 1 and len(scripted(scor).calls) == 1
    assert [f.item_id for f in c.findings] == [m.id for m in criteria.mandatory]
    assert [f.criterion_id for f in s.findings] == [w.id for w in criteria.weighted]
    for f in c.findings:
        assert f.verdict is not None and f.verdict.value == truth["bids"]["bid_01"]["mandatory"][f.item_id]["verdict"]
        assert f.status is FindingStatus.AUTO_ACCEPTED and f.evidence
    assert all(f.score is not None and f.evidence for f in s.findings)
    human = str(scripted(comp).calls[0][1].content)
    assert "Requirement M1:" in human and "the whole bid" in human


def test_the_batched_prompts_are_versioned_and_replace_the_per_item_ones() -> None:
    off = prompts_used(Settings(batch_judgments=False))
    on = prompts_used(Settings(batch_judgments=True))
    assert "compliance_check" in off and "score_criterion" in off
    assert "compliance_batch" in on and "score_batch" in on
    assert "compliance_check" not in on and "bid_facts" in on and len(on) == len(off)


# ------------------------------------------------------------------ validation and repair
def test_a_missing_duplicate_or_unknown_requirement_is_sent_back(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = digital_extractions["bid_01"][0]
    good = _good_compliance(doc, criteria)
    cases = {
        "missing": ComplianceBatch(items=good.items[:-1]),
        "duplicate": ComplianceBatch(items=[*good.items, good.items[0]]),
        "unknown": ComplianceBatch(
            items=[*good.items, good.items[0].model_copy(update={"requirement_id": "M9"})]
        ),
    }
    expected = {"missing": "no result for requirement", "duplicate": "more than once", "unknown": "unknown requirement id"}
    for name, bad in cases.items():
        prov = provider("gemini", [bad, good])
        with Session(engine) as session:
            out = _compliance(session, prov, doc, criteria)
        assert out.results[0].repairs == 1, name
        assert expected[name] in str(scripted(prov).calls[1][-1].content), name
        assert all(f.status is FindingStatus.AUTO_ACCEPTED for f in out.findings), name


def test_a_quote_not_on_the_page_is_repaired_and_names_the_requirement(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = digital_extractions["bid_01"][0]
    good = _good_compliance(doc, criteria)
    bad = good.model_copy(deep=True)
    bad.items[1].evidence[0].quote = "a sentence that is nowhere in this bid at all"
    prov = provider("gemini", [bad, good])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert out.results[0].repairs == 1
    assert str(scripted(prov).calls[1][-1].content).count("M2:") >= 1


def test_a_batch_that_cannot_be_repaired_leaves_every_item_for_review(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = digital_extractions["bid_01"][0]
    broken = ComplianceBatch(items=_good_compliance(doc, criteria).items[:1])
    prov = provider("gemini", [broken])
    with Session(engine) as session:
        out = _compliance(session, prov, doc, criteria)
    assert len(out.findings) == len(criteria.mandatory)
    assert all(f.status is FindingStatus.NEEDS_REVIEW and f.review_reasons for f in out.findings)
    assert len(scripted(prov).calls) == 1 + make_settings().repair_max_attempts


def test_a_score_above_the_maximum_in_a_batch_is_repaired_and_never_recorded_if_it_persists(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = digital_extractions["bid_01"][0]
    good = _good_scores(doc, criteria)
    bad = good.model_copy(deep=True)
    bad.scores[0].score = 15
    prov = provider("gemini", [bad, good])
    with Session(engine) as session:
        out = _scoring(session, prov, doc, criteria)
    assert out.results[0].repairs == 1
    assert "above the maximum" in str(scripted(prov).calls[1][-1].content)
    assert out.findings[0].score == good.scores[0].score

    stubborn = provider("gemini", [bad])
    with Session(engine) as session:
        out = _scoring(session, stubborn, doc, criteria)
    assert out.findings[0].score is None and out.findings[0].status is FindingStatus.NEEDS_REVIEW


def test_a_provider_outage_leaves_everything_for_review(
    engine: Engine, digital_extractions: Extractions, criteria: CriteriaSet
) -> None:
    doc = digital_extractions["bid_01"][0]
    prov = provider("gemini", [RuntimeError("provider is down")])
    with Session(engine) as session:
        out = _scoring(session, prov, doc, criteria)
    assert len(out.findings) == len(criteria.weighted)
    assert all(f.score is None and f.status is FindingStatus.NEEDS_REVIEW for f in out.findings)


# ------------------------------------------------------------------ the whole pipeline
def test_four_calls_per_bid_and_the_same_verdicts_as_the_truth(
    tmp_path: Path, synthetic_full: Path, truth: dict[str, Any]
) -> None:
    settings = Settings(offline=True, data_dir=tmp_path / "var", batch_judgments=True)
    engine = make_engine(settings)
    init_db(engine)
    bids = ("bid_01", "bid_02", "bid_05")  # clean, ICV in an appendix, expired licence
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Batched")
        ingest_document(
            session, settings, tender.id, DocumentRole.RFP,
            (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
        )
        for bid in bids:
            ingest_document(
                session, settings, tender.id, DocumentRole.BID,
                (synthetic_full / truth["bids"][bid]["file"]).read_bytes(), f"{bid}.pdf", bid,
            )
        tender_id = tender.id
    with session_scope(engine) as session:
        summary = run_evaluation(session, settings, tender_id)
    # criteria + (compliance + scoring + facts + risk review) per bid, instead of 13 per bid
    assert summary.counters["calls"] == 1 + 4 * len(bids)
    assert summary.record.prompt_versions["compliance_batch"] == "1"
    assert all(o.status == "OK" for o in summary.outcomes)
    with Session(engine) as session:
        for finding in repo.list_compliance(session, tender_id):
            want = truth["bids"][finding.bid_id]["mandatory"][finding.item_id]["verdict"]
            assert finding.verdict is not None and finding.verdict.value == want, (finding.bid_id, finding.item_id)
        assert len(repo.list_scores(session, tender_id)) == 7 * len(bids)
    engine.dispose()

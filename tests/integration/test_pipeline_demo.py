"""The full demo set (A clean, B ICV in an appendix, C Arabic scan) through the offline pipeline.

Phase 5 'done when': the demo set runs end to end offline. Offline answers are rule-based (see
core/steps/offline.py), so what is asserted here is the pipeline's behaviour, above all the
fail-visible rule: a verdict that disagrees with the ground truth must never be auto-accepted.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.models import DocumentRole, FindingStatus, PageFlag, Verdict
from tenderlens.core.pipeline import RunSummary, run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.store import audit, repo
from tenderlens.store.db import init_db, make_engine, session_scope


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory, synthetic_full: Path, truth: dict[str, Any]) -> Any:
    settings = Settings(offline=True, data_dir=tmp_path_factory.mktemp("demo"))
    engine = make_engine(settings)
    init_db(engine)
    bids = truth["demo_set"]  # {"A": "bid_01", "B": "bid_02", "C": "bid_03"}
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Demo set")
        ingest_document(
            session, settings, tender.id, DocumentRole.RFP,
            (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
        )
        for name, bid_id in bids.items():
            ingest_document(
                session, settings, tender.id, DocumentRole.BID,
                (synthetic_full / "bids" / f"{bid_id}.pdf").read_bytes(), f"{bid_id}.pdf", name,
            )
        tender_id = tender.id
    with session_scope(engine) as session:
        summary: RunSummary = run_evaluation(session, settings, tender_id)

    class Demo:
        pass

    d = Demo()
    d.engine, d.settings, d.tender, d.summary, d.bids = engine, settings, tender_id, summary, bids
    yield d
    engine.dispose()


def test_all_three_demo_bids_are_evaluated_without_failures(demo: Any) -> None:
    assert [(o.bid_id, o.status) for o in demo.summary.outcomes] == [
        ("A", "OK"), ("B", "OK"), ("C", "OK"),
    ]
    with Session(demo.engine) as session:
        for name in "ABC":
            assert len(repo.list_compliance(session, demo.tender, name)) == 4
            assert len(repo.list_scores(session, demo.tender, name)) == 7
        assert audit.verify_chain(session, demo.tender).ok


def test_clean_bids_a_and_b_are_correct_and_need_no_review(demo: Any, truth: dict[str, Any]) -> None:
    with Session(demo.engine) as session:
        for name in "AB":
            truth_bid = truth["bids"][demo.bids[name]]
            for f in repo.list_compliance(session, demo.tender, name):
                assert f.verdict is not None
                assert f.verdict.value == truth_bid["mandatory"][f.item_id]["verdict"], (name, f.item_id)
                assert f.status is FindingStatus.AUTO_ACCEPTED, (name, f.item_id, f.review_reasons)


def test_a_wrong_verdict_is_never_auto_accepted(demo: Any, truth: dict[str, Any]) -> None:
    """The scanned bid C is read imperfectly; every disagreement with the truth is flagged."""
    wrong = auto_wrong = 0
    with Session(demo.engine) as session:
        for name in "ABC":
            truth_bid = truth["bids"][demo.bids[name]]
            for f in repo.list_compliance(session, demo.tender, name):
                expected = truth_bid["mandatory"][f.item_id]["verdict"]
                if f.verdict is None or f.verdict.value != expected:
                    wrong += 1
                    auto_wrong += f.status is FindingStatus.AUTO_ACCEPTED
    assert auto_wrong == 0, f"{auto_wrong} of {wrong} wrong verdicts were auto-accepted"


def test_scan_findings_that_cite_unreadable_pages_or_say_not_found_are_reviewed(
    demo: Any,
) -> None:
    with Session(demo.engine) as session:
        doc = next(
            d for d in repo.list_documents(session, demo.tender, DocumentRole.BID) if d.bid_id == "C"
        )
        findings = [*repo.list_compliance(session, demo.tender, "C"),
                    *repo.list_scores(session, demo.tender, "C")]
    unreadable = {p.number for p in doc.pages if PageFlag.LOW_CONFIDENCE in p.flags}
    assert unreadable, "bid C has at least one page below the OCR confidence threshold"
    for f in findings:
        cited_unreadable = any(e.page in unreadable for e in f.evidence)
        not_found = getattr(f, "verdict", None) is Verdict.NOT_FOUND
        if cited_unreadable or (not_found and unreadable):
            assert f.status is FindingStatus.NEEDS_REVIEW, f
            assert f.review_reasons
    reviewed = [f for f in findings if f.status is FindingStatus.NEEDS_REVIEW]
    assert reviewed, "the scan must produce at least one item for the officer"


def test_the_run_record_counts_the_work(demo: Any) -> None:
    counters = demo.summary.counters
    assert counters["calls"] == 1 + 3 * 11 + counters["whole_bid_searches"]
    assert demo.summary.record.timings_s["total"] > 0
    assert set(demo.summary.record.timings_s) >= {"criteria", "A", "B", "C", "total"}

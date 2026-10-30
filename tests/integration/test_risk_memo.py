"""Risk reviewer, aggregation and memo over digital bids that carry the generator's planted risks.

Phase 6 'done when': the memo exports and contains no ranking. Offline answers are rule-based
(core/steps/offline.py), so what is measured here is the code around the model: reading facts,
calculating arithmetic / dates / price outliers, verifying quotes, storing risks, assembling and
guarding the memo. The bids and expected risks come from the generator's ground truth.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from docx import Document as WordDocument
from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.aggregate import price_statistics
from tenderlens.core.models import DocumentRole, FindingStatus, RiskSource, RiskType
from tenderlens.core.pipeline import run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.core.steps.memo import export_memo, generate_memo, render_text
from tenderlens.core.verify.award import award_language
from tenderlens.store import audit, repo
from tenderlens.store.db import init_db, make_engine, session_scope

# digital bids with a planted rule / model risk, a price outlier, or neither
BIDS = [
    "bid_05", "bid_07", "bid_12", "bid_13", "bid_14", "bid_15", "bid_17", "bid_20", "bid_21",
    "bid_32", "bid_34", "bid_36", "bid_37", "bid_38",
]
CHECKED = {
    RiskType.EXPIRED_DOCUMENT, RiskType.ARITHMETIC_ERROR, RiskType.MISSING_MANDATORY_DOCUMENT,
    RiskType.CONTRADICTION, RiskType.VAGUE_COMMITMENT,
}


@pytest.fixture(scope="module")
def world(
    tmp_path_factory: pytest.TempPathFactory, synthetic_full: Path, truth: dict[str, Any]
) -> Any:
    settings = Settings(offline=True, data_dir=tmp_path_factory.mktemp("risk"))
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Risk set")
        ingest_document(
            session, settings, tender.id, DocumentRole.RFP,
            (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
        )
        for bid_id in BIDS:
            ingest_document(
                session, settings, tender.id, DocumentRole.BID,
                (synthetic_full / truth["bids"][bid_id]["file"]).read_bytes(), f"{bid_id}.pdf",
                bid_id,
            )
        tender_id = tender.id
    with session_scope(engine) as session:
        summary = run_evaluation(session, settings, tender_id)

    class World:
        pass

    w = World()
    w.engine, w.settings, w.tender, w.summary = engine, settings, tender_id, summary
    yield w
    engine.dispose()


def _stored(world: Any, bid_id: str | None = None) -> list[Any]:
    with Session(world.engine) as session:
        return repo.list_risks(session, world.tender, bid_id)


def _expected(truth: dict[str, Any], bid_id: str) -> Counter[str]:
    return Counter(r["type"] for r in truth["bids"][bid_id]["risks"] if RiskType(r["type"]) in CHECKED)


def test_every_planted_risk_is_found_and_none_is_invented(world: Any, truth: dict[str, Any]) -> None:
    for bid_id in BIDS:
        found = Counter(r.type.value for r in _stored(world, bid_id) if r.type in CHECKED)
        assert found == _expected(truth, bid_id), (bid_id, dict(found), dict(_expected(truth, bid_id)))


def test_price_outliers_are_those_of_the_bids_in_this_tender(world: Any, truth: dict[str, Any]) -> None:
    prices = {b: float(truth["bids"][b]["price"]["stated_total"]) for b in BIDS}
    expected = {o.bid_id: o.type for o in price_statistics(prices, world.settings.price_deviation_pct).outliers}
    assert expected, "the chosen bids must contain at least one outlier"
    found = {
        r.bid_id: r.type for r in _stored(world)
        if r.type in (RiskType.PRICE_OUTLIER_LOW, RiskType.PRICE_OUTLIER_HIGH)
    }
    assert found == expected


def test_rule_risks_rest_on_verified_text_layer_evidence_and_are_auto_accepted(world: Any) -> None:
    rule = [
        r for r in _stored(world)
        if r.source is RiskSource.RULE and r.type is not RiskType.SUSPECTED_INJECTION
    ]
    assert rule
    for risk in rule:
        if risk.type is RiskType.MISSING_MANDATORY_DOCUMENT:
            continue  # carries no quote: nothing was found
        assert risk.evidence, (risk.bid_id, risk.type)
        assert all(e.verification.value != "UNVERIFIED" for e in risk.evidence)
        assert risk.status is FindingStatus.AUTO_ACCEPTED, (risk.bid_id, risk.type, risk.review_reasons)


def test_model_found_risks_always_wait_for_the_officer(world: Any) -> None:
    model_risks = [r for r in _stored(world) if r.source is RiskSource.LLM]
    assert {r.type for r in model_risks} == {RiskType.CONTRADICTION, RiskType.VAGUE_COMMITMENT}
    for risk in model_risks:
        assert risk.status is FindingStatus.NEEDS_REVIEW
        assert risk.evidence and all(e.verification.value != "UNVERIFIED" for e in risk.evidence)


def test_injection_risks_from_intake_survive_the_risk_step(world: Any, truth: dict[str, Any]) -> None:
    flagged = {b for b in BIDS if truth["bids"][b]["injection"]}
    found = {r.bid_id for r in _stored(world) if r.type is RiskType.SUSPECTED_INJECTION}
    assert flagged and found == flagged


def test_a_second_run_does_not_duplicate_risks(world: Any) -> None:
    before = Counter((r.bid_id, r.type) for r in _stored(world))
    with session_scope(world.engine) as session:
        run_evaluation(session, world.settings, world.tender)
    assert Counter((r.bid_id, r.type) for r in _stored(world)) == before


# ------------------------------------------------------------------ memo
@pytest.fixture(scope="module")
def memo_result(world: Any, tmp_path_factory: pytest.TempPathFactory) -> Any:
    out = tmp_path_factory.mktemp("memo") / "memo.docx"
    with session_scope(world.engine) as session:
        result = generate_memo(session, world.settings, world.tender)
        path = export_memo(session, world.settings, result.memo, out)
    return result.memo, path


def test_the_memo_exports_with_the_run_id_in_the_footer(world: Any, memo_result: Any) -> None:
    memo, path = memo_result
    assert path.exists() and path.suffix == ".docx"
    document = WordDocument(str(path))
    footer = document.sections[0].footer.paragraphs[0].text
    with Session(world.engine) as session:
        latest = repo.list_runs(session, world.tender)[-1]["run_id"]
    assert memo.run_id in footer and memo.run_id == latest  # the memo names the latest run


def test_the_memo_lists_bids_by_id_and_contains_no_ranking(memo_result: Any) -> None:
    memo, path = memo_result
    assert [r.bid_id for r in memo.compliance] == sorted(BIDS)
    assert [r.bid_id for r in memo.scores] == sorted(BIDS)
    text = render_text(memo)
    document = WordDocument(str(path))
    file_text = "\n".join(p.text for p in document.paragraphs) + "\n".join(
        c.text for t in document.tables for row in t.rows for c in row.cells
    )
    assert award_language(text) == []
    assert award_language(file_text) == []
    assert "alphabetical order" in file_text


def test_the_memo_shows_what_still_needs_a_human(world: Any, memo_result: Any) -> None:
    memo, _ = memo_result
    with Session(world.engine) as session:
        pending = sum(
            1 for f in [*repo.list_compliance(session, world.tender), *repo.list_scores(session, world.tender),
                        *repo.list_risks(session, world.tender)]
            if f.status is FindingStatus.NEEDS_REVIEW
        )
    assert len(memo.review_items) == pending
    assert all(item.reasons for item in memo.review_items)


def test_the_memo_is_audited_and_the_chain_is_intact(world: Any, memo_result: Any) -> None:
    with Session(world.engine) as session:
        kinds = [json.loads(e.payload)["event_type"] for e in audit.list_events(session, world.tender)]
        assert "memo_generated" in kinds and "memo_exported" in kinds
        assert "risks_reviewed" in kinds
        assert audit.verify_chain(session, world.tender).ok

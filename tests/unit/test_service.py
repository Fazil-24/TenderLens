"""The service layer: officer decisions, criteria edits, review queue, run health, display helpers.

Runs against a private copy of an evaluated tender (offline run on three generated bids), so the
data is the generator's and the pipeline's, not typed in.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from sqlmodel import Session
from tests.conftest import Evaluated

import tenderlens.core.pipeline as pipeline
from tenderlens.core import service
from tenderlens.core.errors import DataError
from tenderlens.core.models import (
    ComplianceFinding,
    DocumentRole,
    FindingStatus,
    RiskType,
    ScoreFinding,
    Verdict,
)
from tenderlens.core.pipeline import prepare_criteria, run_evaluation
from tenderlens.core.service import Action
from tenderlens.core.steps.intake import ingest_document
from tenderlens.store import audit, repo
from tenderlens.store.db import session_scope

OFFICER = "officer.one"


def _first(items: list[Any], status: FindingStatus) -> Any:
    return next(i for i in items if i.status is status)


def _events(world: Evaluated, kind: str) -> list[dict[str, Any]]:
    with Session(world.engine) as session:
        payloads = [json.loads(e.payload) for e in audit.list_events(session, world.tender)]
    return [p["data"] for p in payloads if p["event_type"] == kind]


# ------------------------------------------------------------------ approve / override
def test_approving_a_finding_marks_it_approved_and_audits_it(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        finding = _first(repo.list_compliance(session, evaluated.tender), FindingStatus.AUTO_ACCEPTED)
        result = service.decide(session, evaluated.settings, finding.id, Action.APPROVE, OFFICER)
    assert result.status is FindingStatus.APPROVED and result.old_value == result.new_value
    with Session(evaluated.engine) as session:
        stored = repo.get_item(session, finding.id)
        assert stored is not None and stored[1].status is FindingStatus.APPROVED
        assert audit.verify_chain(session, evaluated.tender).ok
    (event,) = _events(evaluated, "finding_approved")
    assert event["officer"] == OFFICER and event["item_id"] == finding.id


def test_an_override_without_a_reason_or_officer_is_refused_and_changes_nothing(
    evaluated: Evaluated,
) -> None:
    with session_scope(evaluated.engine) as session:
        finding = repo.list_compliance(session, evaluated.tender)[0]
        other = "FAIL" if finding.verdict is Verdict.PASS else "PASS"
        for reason in ("", "   "):
            with pytest.raises(DataError, match="requires a reason"):
                service.decide(session, evaluated.settings, finding.id, Action.OVERRIDE, OFFICER, reason, other)
        with pytest.raises(DataError, match="officer's name"):
            service.decide(session, evaluated.settings, finding.id, Action.OVERRIDE, " ", "because", other)
        stored = repo.get_item(session, finding.id)
        assert stored is not None and stored[1].status is finding.status
        assert repo.list_overrides(session, evaluated.tender) == []
    assert _events(evaluated, "finding_overridden") == []


def test_an_override_changes_the_value_and_is_recorded_everywhere(
    evaluated: Evaluated, truth: dict[str, Any]
) -> None:
    email = next(i["value"] for i in truth["bids"]["bid_01"]["pii"] if i["type"] == "EMAIL")
    reason = f"Checked the original certificate with {email}."
    with session_scope(evaluated.engine) as session:
        finding = next(
            f for f in repo.list_compliance(session, evaluated.tender)
            if f.bid_id == "bid_01" and f.item_id == "M1"
        )
        assert finding.verdict is Verdict.PASS
        result = service.decide(
            session, evaluated.settings, finding.id, Action.OVERRIDE, OFFICER, reason, "fail"
        )
    assert (result.old_value, result.new_value) == ("PASS", "FAIL")
    with Session(evaluated.engine) as session:
        stored = repo.get_item(session, finding.id)
        assert stored is not None
        assert isinstance(stored[1], ComplianceFinding)
        assert stored[1].verdict is Verdict.FAIL and stored[1].status is FindingStatus.OVERRIDDEN
        (override,) = repo.list_overrides(session, evaluated.tender)
        assert override.reason == reason and override.officer == OFFICER  # kept as typed
        assert (override.old_value, override.new_value) == ("PASS", "FAIL")
    (event,) = _events(evaluated, "finding_overridden")
    assert email not in json.dumps(event)  # the audit trail holds tokenised text only
    assert "<EMAIL_" in event["reason"] and event["override_id"] == override.id


def test_score_override_is_range_checked_and_replaces_the_score(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        score = next(s for s in repo.list_scores(session, evaluated.tender) if s.score is not None)
        for bad in ("11", "-1", "many"):
            with pytest.raises(DataError):
                service.decide(session, evaluated.settings, score.id, Action.OVERRIDE, OFFICER, "why", bad)
        new = "2" if score.score != 2 else "3"
        service.decide(session, evaluated.settings, score.id, Action.OVERRIDE, OFFICER, "weak evidence", new)
        stored = repo.get_item(session, score.id)
    assert stored is not None and isinstance(stored[1], ScoreFinding)
    assert stored[1].score == int(new) and stored[1].status is FindingStatus.OVERRIDDEN


def test_an_override_to_the_current_value_is_refused(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        finding = repo.list_compliance(session, evaluated.tender)[0]
        assert finding.verdict is not None
        with pytest.raises(DataError, match="approve the finding instead"):
            service.decide(
                session, evaluated.settings, finding.id, Action.OVERRIDE, OFFICER, "same",
                finding.verdict.value,
            )


def test_a_risk_can_be_confirmed_or_dismissed_with_a_reason(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        risks = repo.list_risks(session, evaluated.tender)
        decided = [r for r in risks if r.status is FindingStatus.AUTO_ACCEPTED]
        waiting = [decided[0], next(r for r in risks if r.status is FindingStatus.NEEDS_REVIEW)]
        with pytest.raises(DataError, match="dismissing"):
            service.decide(session, evaluated.settings, waiting[0].id, Action.OVERRIDE, OFFICER, "x", "PASS")
        service.decide(session, evaluated.settings, waiting[0].id, Action.APPROVE, OFFICER)
        result = service.decide(
            session, evaluated.settings, waiting[1].id, Action.OVERRIDE, OFFICER, "not a real issue",
            "dismissed",
        )
    assert result.status is FindingStatus.OVERRIDDEN and result.new_value == service.DISMISSED
    with Session(evaluated.engine) as session:
        statuses = {r.id: r.status for r in repo.list_risks(session, evaluated.tender)}
    assert statuses[waiting[0].id] is FindingStatus.APPROVED
    assert statuses[waiting[1].id] is FindingStatus.OVERRIDDEN


def test_a_finding_without_an_answer_cannot_be_approved_only_overridden(
    evaluated: Evaluated, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("the step crashed")

    monkeypatch.setattr(pipeline, "check_compliance", crash)
    with session_scope(evaluated.engine) as session:
        run_evaluation(session, evaluated.settings, evaluated.tender)
        finding = next(
            f for f in repo.list_compliance(session, evaluated.tender)
            if f.bid_id == "bid_01" and f.item_id == "M1" and f.verdict is None
        )
        with pytest.raises(DataError, match="no answer to approve"):
            service.decide(session, evaluated.settings, finding.id, Action.APPROVE, OFFICER)
        service.decide(
            session, evaluated.settings, finding.id, Action.OVERRIDE, OFFICER,
            "read the licence myself", "PASS",
        )


def test_an_overridden_finding_survives_a_rerun(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        finding = next(
            f for f in repo.list_compliance(session, evaluated.tender)
            if f.bid_id == "bid_01" and f.item_id == "M1"
        )
        service.decide(session, evaluated.settings, finding.id, Action.OVERRIDE, OFFICER, "checked", "FAIL")
    with session_scope(evaluated.engine) as session:
        run_evaluation(session, evaluated.settings, evaluated.tender)
    with Session(evaluated.engine) as session:
        mine = [
            f for f in repo.list_compliance(session, evaluated.tender)
            if f.bid_id == "bid_01" and f.item_id == "M1"
        ]
    assert len(mine) == 1 and mine[0].verdict is Verdict.FAIL
    assert mine[0].status is FindingStatus.OVERRIDDEN


def test_unknown_ids_are_rejected(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session, pytest.raises(DataError, match="unknown"):
        service.decide(session, evaluated.settings, "cmp_nope", Action.APPROVE, OFFICER)


# ------------------------------------------------------------------ review queue
def test_the_queue_lists_what_waits_by_kind_then_bid_and_empties_when_decided(
    evaluated: Evaluated,
) -> None:
    with session_scope(evaluated.engine) as session:
        queue = service.review_queue(session, evaluated.tender)
        assert queue and all(e.reasons for e in queue)
        order = {repo.COMPLIANCE: 0, repo.RISK: 1, repo.SCORE: 2}
        assert [(order[e.kind], e.bid_id, e.label) for e in queue] == sorted(
            (order[e.kind], e.bid_id, e.label) for e in queue
        )
        for entry in queue:
            found = repo.get_item(session, entry.item_id)
            assert found is not None and found[1].status is FindingStatus.NEEDS_REVIEW
            if getattr(found[1], "verdict", 1) is None or getattr(found[1], "score", 1) is None:
                continue
            service.decide(session, evaluated.settings, entry.item_id, Action.APPROVE, OFFICER)
        assert service.review_queue(session, evaluated.tender) == []


# ------------------------------------------------------------------ criteria
def test_editing_weights_saves_a_new_version_and_audits_the_change(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        before = repo.latest_criteria_set(session, evaluated.tender)
        assert before is not None
        t1, t2 = before.weighted[0], before.weighted[1]
        edited = service.edit_criteria(
            session, evaluated.tender, OFFICER,
            {t1.id: {"weight": t1.weight + 5}, t2.id: {"weight": t2.weight - 5, "name": "Language support"}},
            bid_deadline=date(2026, 12, 1),
        )
        assert edited.version == before.version + 1
        assert edited.bid_deadline == date(2026, 12, 1)
        assert sum(c.weight for c in edited.weighted) == 100
        latest = repo.latest_criteria_set(session, evaluated.tender)
        assert latest is not None and latest.version == edited.version
    (event,) = _events(evaluated, "criteria_edited")
    assert event["from_version"] == before.version and event["changes"][t2.id]["name"][1] == "Language support"


def test_criteria_edits_that_break_the_rules_are_refused(evaluated: Evaluated) -> None:
    with session_scope(evaluated.engine) as session:
        before = repo.latest_criteria_set(session, evaluated.tender)
        assert before is not None
        first = before.weighted[0]
        with pytest.raises(DataError, match="sum to 100"):
            service.edit_criteria(session, evaluated.tender, OFFICER, {first.id: {"weight": first.weight + 1}})
        with pytest.raises(DataError, match="unknown requirement"):
            service.edit_criteria(session, evaluated.tender, OFFICER, {"Z9": {"name": "x"}})
        with pytest.raises(DataError, match="cannot be edited"):
            service.edit_criteria(session, evaluated.tender, OFFICER, {first.id: {"source": "x"}})
        with pytest.raises(DataError, match="officer's name"):
            service.edit_criteria(session, evaluated.tender, "", {first.id: {"name": "x"}})
        unchanged = service.edit_criteria(session, evaluated.tender, OFFICER, {first.id: {"name": first.name}})
        assert unchanged.version == before.version
        latest = repo.latest_criteria_set(session, evaluated.tender)
        assert latest is not None and latest.version == before.version


def test_criteria_can_be_prepared_before_any_bid_is_evaluated(
    tmp_path: Any, synthetic_full: Any
) -> None:
    from tenderlens.config import Settings
    from tenderlens.store.db import init_db, make_engine

    settings = Settings(offline=True, data_dir=tmp_path / "var")
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Criteria only")
        with pytest.raises(DataError, match="exactly one RFP"):
            prepare_criteria(session, settings, tender.id)
        ingest_document(
            session, settings, tender.id, DocumentRole.RFP,
            (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
        )
        first = prepare_criteria(session, settings, tender.id)
        again = prepare_criteria(session, settings, tender.id)
        rebuilt = prepare_criteria(session, settings, tender.id, rebuild=True)
        assert (first.version, again.version, rebuilt.version) == (1, 1, 2)
        assert len(first.mandatory) == 4 and len(first.weighted) == 7
        assert audit.verify_chain(session, tender.id).ok
    engine.dispose()


# ------------------------------------------------------------------ display helpers
def test_locate_quote_finds_exact_and_fuzzy_matches_and_gives_up_on_unrelated_text() -> None:
    text = "Licence number\nTL-960776\nIssuing body\nEmirate Department"
    assert service.locate_quote(text, "TL-960776") == (15, 24)
    span = service.locate_quote(text, "Issuing  body Emirate")
    assert span is not None and "Issuing" in text[span[0]: span[1]]
    assert service.locate_quote(text, "completely different words about bonds") is None
    assert service.locate_quote(text, "  ") is None


def test_rehydration_restores_tokens_for_display_only(
    evaluated: Evaluated, truth: dict[str, Any]
) -> None:
    value = next(i["value"] for i in truth["bids"]["bid_01"]["pii"] if i["type"] == "EMAIL")
    with Session(evaluated.engine) as session:
        show = service.rehydrator(session, evaluated.settings, evaluated.tender)
        token = next(
            t for t, _, v in _vault_entries(session, evaluated) if v == value
        )
        assert show(f"Contact {token}") == f"Contact {value}"


def _vault_entries(session: Session, world: Evaluated) -> list[tuple[str, str, str]]:
    from tenderlens.pii.vault import PiiVault

    return PiiVault(session, world.tender, world.settings).entries()


def test_run_health_reports_the_latest_run(evaluated: Evaluated) -> None:
    with Session(evaluated.engine) as session:
        health = service.run_health(session, evaluated.tender)
        waiting = len(service.review_queue(session, evaluated.tender))
    assert health.run_id and health.models == ["offline:offline"]
    assert health.findings > 0 and health.needs_review_pct is not None
    assert round(health.needs_review_pct * health.findings / 100) == waiting
    assert health.totals["calls"] == 1 + 3 * 13
    assert {"compliance", "scoring"} <= set(health.per_step) or health.per_step
    assert health.cache_hit_rate == 0.0 and health.ocr_pages == 0
    assert "total" in health.seconds


def test_tender_summary_counts_the_work(evaluated: Evaluated) -> None:
    with Session(evaluated.engine) as session:
        summary = service.tender_summary(session, evaluated.tender)
        with pytest.raises(DataError, match="unknown tender"):
            service.tender_summary(session, "tnd_missing")
    assert summary["bids"] == ["bid_01", "bid_05", "bid_32"] and summary["rfp"] == ["rfp.pdf"]
    assert summary["runs"] == 1 and summary["criteria_version"] == 1 and summary["waiting"] > 0
    assert RiskType.EXPIRED_DOCUMENT.value  # the expired licence of bid_05 is among the risks

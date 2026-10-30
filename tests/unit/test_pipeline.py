"""The pipeline end to end on the digital demo bids (A and B), offline and with failures injected."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, select

import tenderlens.core.pipeline as pipeline
from tenderlens.config import Settings
from tenderlens.core.errors import DataError, FatalError
from tenderlens.core.models import DocumentRole, FindingStatus, VerificationStatus
from tenderlens.core.pipeline import run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.llm.fake import OFFLINE_RESPONDERS, OfflineChatModel, ScriptedChatModel
from tenderlens.llm.providers import CircuitBreaker, Provider
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit, repo
from tenderlens.store.db import FindingRow, init_db, make_engine, session_scope

A, B = "bid_01", "bid_02"
SECRET = "a-placeholder-secret-for-snapshot-tests"  # a config value, not document data


@pytest.fixture
def world(tmp_path: Path, synthetic_full: Path) -> Any:
    """A fresh database, and a helper that creates a tender with the RFP and the given bids."""
    settings = Settings(offline=True, data_dir=tmp_path / "var", google_api_key=SECRET)
    engine = make_engine(settings)
    init_db(engine)

    def new_tender(bids: tuple[str, ...] = (A, B), with_rfp: bool = True) -> str:
        with session_scope(engine) as session:
            tender = repo.create_tender(session, "Pipeline test")
            if with_rfp:
                ingest_document(
                    session, settings, tender.id, DocumentRole.RFP,
                    (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
                )
            for bid in bids:
                ingest_document(
                    session, settings, tender.id, DocumentRole.BID,
                    (synthetic_full / "bids" / f"{bid}.pdf").read_bytes(), f"{bid}.pdf", bid,
                )
            return tender.id

    class World:
        pass

    w = World()
    w.settings, w.engine, w.new_tender = settings, engine, new_tender
    yield w
    engine.dispose()


def _run(world: Any, tender: str, settings: Settings | None = None, **kw: Any) -> Any:
    with session_scope(world.engine) as session:
        return run_evaluation(session, settings or world.settings, tender, **kw)


def _events(world: Any, tender: str, kind: str | None = None) -> list[dict[str, Any]]:
    with Session(world.engine) as session:
        payloads = [json.loads(e.payload) for e in audit.list_events(session, tender)]
    return [p for p in payloads if kind is None or p["event_type"] == kind]


# ------------------------------------------------------------------ the happy path
def test_the_demo_bids_run_end_to_end_and_agree_with_the_ground_truth(
    world: Any, truth: dict[str, Any]
) -> None:
    tender = world.new_tender()
    summary = _run(world, tender)
    assert [o.bid_id for o in summary.outcomes] == [A, B] and all(o.status == "OK" for o in summary.outcomes)
    assert len(summary.criteria.mandatory) == 4 and len(summary.criteria.weighted) == 7
    with Session(world.engine) as session:
        for bid in (A, B):
            found = {f.item_id: f for f in repo.list_compliance(session, tender, bid)}
            assert len(found) == 4 and len(repo.list_scores(session, tender, bid)) == 7
            for item_id, finding in found.items():
                expected = truth["bids"][bid]["mandatory"][item_id]
                assert finding.verdict is not None and finding.verdict.value == expected["verdict"]
                assert finding.evidence and all(
                    e.verification is not VerificationStatus.UNVERIFIED for e in finding.evidence
                )
        # demo bid B: the ICV certificate is only in an appendix, and it was found there
        m2 = next(f for f in repo.list_compliance(session, tender, B) if f.item_id == "M2")
        assert m2.evidence[0].page == truth["bids"][B]["mandatory"]["M2"]["evidence_page"]


def test_every_step_is_audited_and_the_run_record_is_complete(world: Any) -> None:
    tender = world.new_tender()
    summary = _run(world, tender)
    kinds = [e["event_type"] for e in _events(world, tender)]
    for expected in ("run_started", "pii_tokenised", "criteria_built", "bid_started", "llm_call",
                     "bid_finished", "run_finished"):
        assert expected in kinds, expected
    assert kinds.index("run_started") < kinds.index("criteria_built") < kinds.index("bid_started")
    with Session(world.engine) as session:
        assert audit.verify_chain(session, tender).ok
        (run,) = repo.list_runs(session, tender)
        assert repo.latest_criteria_set(session, tender).version == 1  # type: ignore[union-attr]
    assert run["run_id"] == summary.record.run_id
    assert run["model_ids"] == ["offline:offline"]
    assert run["prompt_versions"] == {
        "criteria_extract": "1", "compliance_check": "2", "score_criterion": "2",
        "bid_facts": "1", "risk_review": "1",
    }
    assert {"criteria", A, B, "total"} <= set(run["timings_s"])
    assert run["config_snapshot"]["offline"] is True and run["finished_at"]
    assert run["bids"][A]["status"] == "OK"
    # criteria + (4 compliance + 7 scoring + facts + risk review) calls per bid
    assert run["counters"]["calls"] == 1 + 2 * 13
    assert SECRET not in json.dumps(run)  # secrets never reach the stored config snapshot


def test_a_second_run_reuses_the_criteria_and_replaces_unreviewed_findings(world: Any) -> None:
    tender = world.new_tender()
    _run(world, tender)
    _run(world, tender)
    assert [e["event_type"] for e in _events(world, tender)].count("criteria_loaded") == 1
    with Session(world.engine) as session:
        assert repo.latest_criteria_set(session, tender).version == 1  # type: ignore[union-attr]
        assert len(repo.list_compliance(session, tender)) == 8  # not 16
        assert len(repo.list_scores(session, tender)) == 14
    _run(world, tender, rebuild_criteria=True)
    with Session(world.engine) as session:
        assert repo.latest_criteria_set(session, tender).version == 2  # type: ignore[union-attr]


def test_a_finding_an_officer_has_approved_survives_a_rerun_without_a_duplicate(world: Any) -> None:
    tender = world.new_tender(bids=(A,))
    _run(world, tender)
    with session_scope(world.engine) as session:
        row = session.exec(
            select(FindingRow).where(FindingRow.tender_id == tender, FindingRow.kind == repo.COMPLIANCE)
        ).first()
        assert row is not None
        row.status = FindingStatus.APPROVED.value
        row.payload = {**row.payload, "status": FindingStatus.APPROVED.value}
        session.add(row)
        approved_item = row.payload["item_id"]
    _run(world, tender)
    with Session(world.engine) as session:
        items = [f for f in repo.list_compliance(session, tender) if f.item_id == approved_item]
        assert len(items) == 1 and items[0].status is FindingStatus.APPROVED
        assert len(repo.list_compliance(session, tender)) == 4


def test_an_auto_accepted_finding_always_has_verified_evidence_on_readable_pages(
    world: Any,
) -> None:
    tender = world.new_tender()
    _run(world, tender)
    with Session(world.engine) as session:
        docs = {d.bid_id: d for d in repo.list_documents(session, tender, DocumentRole.BID)}
        findings = [*repo.list_compliance(session, tender), *repo.list_scores(session, tender)]
    assert findings
    for f in findings:
        if f.status is not FindingStatus.AUTO_ACCEPTED:
            continue
        assert f.confidence >= Settings().confidence_threshold
        for e in f.evidence:
            assert e.verification is not VerificationStatus.UNVERIFIED
            assert not docs[f.bid_id].pages[e.page - 1].flags  # no low-confidence / injection page


# ------------------------------------------------------------------ failure isolation
def test_one_failing_branch_does_not_fail_the_bid_or_the_run(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = pipeline.check_compliance

    def flaky(runner: Any, doc: Any, criteria: Any, settings: Any, tender_id: str, bid_id: str) -> Any:
        if bid_id == B:
            raise RuntimeError("the compliance step crashed")
        return real(runner, doc, criteria, settings, tender_id, bid_id)

    monkeypatch.setattr(pipeline, "check_compliance", flaky)
    tender = world.new_tender()
    summary = _run(world, tender)
    a, b = summary.outcomes
    assert (a.bid_id, a.status) == (A, "OK") and (b.bid_id, b.status) == (B, "PARTIAL")
    assert "compliance: RuntimeError: the compliance step crashed" in b.errors
    assert len(b.compliance) == 4 and len(b.scores) == 7
    assert all(f.verdict is None and f.status is FindingStatus.NEEDS_REVIEW for f in b.compliance)
    assert "the compliance step failed for this bid" in b.compliance[0].review_reasons[0]
    assert all(f.score is not None for f in b.scores)  # the other branch still delivered
    assert [e["data"]["bid_id"] for e in _events(world, tender, "bid_failed")] == [B]
    assert summary.counters["bids_failed"] == 1
    with Session(world.engine) as session:  # what was produced is stored
        assert len(repo.list_compliance(session, tender, B)) == 4


def test_a_bid_whose_two_branches_both_fail_is_marked_failed_and_the_next_bid_still_runs(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise ValueError("boom")

    real_c, real_s = pipeline.check_compliance, pipeline.score_bid

    def only_a(real: Any) -> Any:
        def wrapper(runner: Any, doc: Any, criteria: Any, settings: Any, tender_id: str, bid_id: str) -> Any:
            if bid_id == A:
                broken()
            return real(runner, doc, criteria, settings, tender_id, bid_id)
        return wrapper

    monkeypatch.setattr(pipeline, "check_compliance", only_a(real_c))
    monkeypatch.setattr(pipeline, "score_bid", only_a(real_s))
    tender = world.new_tender()
    a, b = _run(world, tender).outcomes
    assert a.status == "FAILED" and len(a.errors) == 2 and b.status == "OK"


def test_a_fatal_error_stops_the_run_and_is_audited_before_it_propagates(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fatal(*args: Any, **kw: Any) -> Any:
        raise FatalError("the database is unavailable")

    monkeypatch.setattr(pipeline, "check_compliance", fatal)
    tender = world.new_tender()
    with pytest.raises(FatalError, match="database is unavailable"):
        _run(world, tender)
    (failure,) = _events(world, tender, "run_failed")
    assert failure["data"]["error"] == "FatalError" and "unavailable" in failure["data"]["reason"]


def test_a_tender_without_an_rfp_or_without_bids_is_rejected_clearly(world: Any) -> None:
    with pytest.raises(DataError, match="exactly one RFP"):
        _run(world, world.new_tender(with_rfp=False))
    with pytest.raises(DataError, match="has no bids"):
        _run(world, world.new_tender(bids=()))


# ------------------------------------------------------------------ safety properties
def test_no_prompt_sent_by_the_pipeline_contains_a_planted_pii_value(
    world: Any, truth: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    for schema, responder in list(OFFLINE_RESPONDERS.items()):
        def spy(messages: Any, _fn: Any = responder) -> Any:
            sent.append("\n".join(str(m.content) for m in messages))
            return _fn(messages)
        monkeypatch.setitem(OFFLINE_RESPONDERS, schema, spy)
    tender = world.new_tender()
    _run(world, tender)
    prompts = "\n".join(sent)
    assert "<PERSON_" in prompts or "<EMAIL_" in prompts  # tokens, not values, went out
    values = [i["value"] for bid in (A, B) for i in truth["bids"][bid]["pii"]]
    values += [i["value"] for i in truth["rfp"]["pii"]]
    assert values and not [v for v in values if v in prompts]
    with Session(world.engine) as session:
        assert PiiVault(session, tender, world.settings).leaks(prompts) == []


def test_pages_with_suspected_injection_are_labelled_and_their_findings_reviewed(
    world: Any, truth: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    for schema, responder in list(OFFLINE_RESPONDERS.items()):
        def spy(messages: Any, _fn: Any = responder) -> Any:
            sent.append(str(messages[1].content))
            return _fn(messages)
        monkeypatch.setitem(OFFLINE_RESPONDERS, schema, spy)
    injected = "bid_08"  # hidden white-text injection on page 8
    page = truth["bids"][injected]["injection"]["page"]
    tender = world.new_tender(bids=(injected,))
    _run(world, tender)
    assert any(f"[Page {page} |" in p and "WARNING: suspected prompt injection" in p for p in sent)
    with Session(world.engine) as session:
        findings = [*repo.list_compliance(session, tender), *repo.list_scores(session, tender)]
    citing = [f for f in findings if any(e.page == page for e in f.evidence)]
    assert citing, "the injected page should be cited by at least one finding"
    for f in citing:
        assert f.status is FindingStatus.NEEDS_REVIEW
        assert any("suspected prompt injection" in r for r in f.review_reasons)


# ------------------------------------------------------------------ reliability inside the pipeline
def test_a_failing_primary_provider_falls_back_and_the_breaker_stops_calling_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = world.settings.model_copy(update={"offline": False, "retry_initial_wait_s": 0.0,
                                                  "retry_max_wait_s": 0.0})
    dead_key = RuntimeError("API key not valid")
    primary = ScriptedChatModel(script=[dead_key])

    def providers(s: Settings) -> list[Provider]:
        def breaker() -> CircuitBreaker:
            return CircuitBreaker(s.breaker_failures, s.breaker_cooldown_s)

        return [Provider("primary", "primary-model", primary, breaker()),
                Provider("backup", "backup-model", OfflineChatModel(), breaker())]

    monkeypatch.setattr(pipeline, "build_providers", providers)
    tender = world.new_tender(bids=(A,))
    summary = _run(world, tender, settings)
    assert summary.outcomes[0].status == "OK"
    assert summary.counters["fallbacks"] > 0
    assert len(_events(world, tender, "llm_fallback")) > 0
    assert len(_events(world, tender, "llm_breaker_skip")) > 0  # breaker opened after 3 failures
    assert len(primary.calls) == settings.breaker_failures  # then it was not called at all
    served = {e["data"]["provider"] for e in _events(world, tender, "llm_call")}
    assert served == {"backup"}
    assert summary.record.model_ids == ["primary:primary-model", "backup:backup-model"]


def test_run_evaluation_needs_a_configured_provider_when_online(
    world: Any,
) -> None:
    settings = world.settings.model_copy(update={"offline": False, "google_api_key": None,
                                                  "openai_api_key": None})
    tender = world.new_tender(bids=(A,))
    with pytest.raises(FatalError, match="no LLM provider"):
        _run(world, tender, settings)
    assert len(_events(world, tender, "run_failed")) == 1


# ------------------------------------------------------------------ risk step
def test_a_failing_risk_review_marks_the_bid_partial_and_keeps_its_findings(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = pipeline.review_bid

    def flaky(runner: Any, doc: Any, criteria: Any, compliance: Any, settings: Any,
              tender_id: str, bid_id: str) -> Any:
        if bid_id == B:
            raise RuntimeError("the risk step crashed")
        return real(runner, doc, criteria, compliance, settings, tender_id, bid_id)

    monkeypatch.setattr(pipeline, "review_bid", flaky)
    tender = world.new_tender()
    a, b = _run(world, tender).outcomes
    assert (a.status, b.status) == ("OK", "PARTIAL")
    assert "risk review: RuntimeError: the risk step crashed" in b.errors
    with Session(world.engine) as session:
        assert len(repo.list_compliance(session, tender, B)) == 4
        assert len(repo.list_scores(session, tender, B)) == 7
        (run,) = repo.list_runs(session, tender)
    assert set(run["prices"]) == {A}  # the price of B could not be read; none was invented


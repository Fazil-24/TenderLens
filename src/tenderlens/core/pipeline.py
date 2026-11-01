"""The evaluation pipeline (spec §6.1): deterministic order, the LLM only at judgment points.

    ingested documents -> tokenise (PII) -> criteria (build or load) ->
    for each bid, in isolation: RunnableParallel(compliance, scoring) -> routing -> save

The order of steps never depends on the model. One bid failing, or one branch of a bid failing,
never fails the run: the affected items are stored as NEEDS_REVIEW with the error. Only a
`FatalError` (misconfiguration, a PII leak, no criteria) stops the run, and it is audited first.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any

from langchain_core.runnables import RunnableLambda, RunnableParallel
from sqlmodel import Session

import tenderlens.core.steps.offline  # noqa: F401 - registers the offline responders
from tenderlens.config import Settings
from tenderlens.core.aggregate import price_statistics
from tenderlens.core.errors import DataError, FatalError
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    Document,
    DocumentRole,
    FindingStatus,
    RiskFlag,
    RunRecord,
    ScoreFinding,
    new_id,
)
from tenderlens.core.routing import route
from tenderlens.core.steps.compliance import StepOutput, check_compliance
from tenderlens.core.steps.criteria import build_criteria
from tenderlens.core.steps.risk import price_outlier_risks, review_bid
from tenderlens.core.steps.schemas import BidFacts
from tenderlens.core.steps.scoring import ScoringOutput, score_bid
from tenderlens.llm.cache import ResponseCache
from tenderlens.llm.providers import ProviderChain, build_providers
from tenderlens.llm.runner import LlmResult, LlmRunner, SessionRecorder
from tenderlens.obs.logging import get_logger, log_context
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit, repo

log = get_logger("tenderlens.pipeline")

Progress = Callable[[str, str | None, str], None]

PROMPTS_USED = (
    "criteria_extract", "compliance_check", "score_criterion", "bid_facts", "risk_review",
)
BATCH_PROMPTS = {"compliance_check": "compliance_batch", "score_criterion": "score_batch"}


def prompts_used(settings: Settings) -> tuple[str, ...]:
    """The prompts a run uses: the batched ones replace the per-item ones when enabled."""
    if not settings.batch_judgments:
        return PROMPTS_USED
    return tuple(BATCH_PROMPTS.get(p, p) for p in PROMPTS_USED)


@dataclass
class BidOutcome:
    bid_id: str
    status: str  # OK | PARTIAL (one branch failed) | FAILED (both failed)
    compliance: list[ComplianceFinding] = field(default_factory=list)
    scores: list[ScoreFinding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def needs_review(self) -> int:
        items = [*self.compliance, *self.scores]
        return sum(1 for f in items if f.status is FindingStatus.NEEDS_REVIEW)


@dataclass
class RunSummary:
    record: RunRecord
    criteria: CriteriaSet
    outcomes: list[BidOutcome]
    counters: dict[str, int]


class _BranchFailure:
    def __init__(self, error: str) -> None:
        self.error = error


def _load_documents(session: Session, tender_id: str) -> tuple[Document, list[Document]]:
    rfps = repo.list_documents(session, tender_id, DocumentRole.RFP)
    if len(rfps) != 1:
        raise DataError(
            f"tender {tender_id} needs exactly one RFP document, found {len(rfps)}; "
            "ingest it with `tenderlens ingest --role rfp`"
        )
    bids = repo.list_documents(session, tender_id, DocumentRole.BID)
    if not bids:
        raise DataError(f"tender {tender_id} has no bids; ingest them with `tenderlens ingest`")
    return rfps[0], bids


def _placeholder_compliance(
    criteria: CriteriaSet, settings: Settings, tender_id: str, bid_id: str, error: str
) -> list[ComplianceFinding]:
    out = []
    for item in criteria.mandatory:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=[], settings=settings,
            answer_errors=[f"the compliance step failed for this bid: {error}"],
        )
        out.append(
            ComplianceFinding(
                tender_id=tender_id, bid_id=bid_id, item_id=item.id, confidence=0.0,
                status=status, review_reasons=reasons,
            )
        )
    return out


def _placeholder_scores(
    criteria: CriteriaSet, settings: Settings, tender_id: str, bid_id: str, error: str
) -> list[ScoreFinding]:
    out = []
    for criterion in criteria.weighted:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=[], settings=settings,
            answer_errors=[f"the scoring step failed for this bid: {error}"],
        )
        out.append(
            ScoreFinding(
                tender_id=tender_id, bid_id=bid_id, criterion_id=criterion.id, score=None,
                max_score=criterion.max_score, confidence=0.0, status=status,
                review_reasons=reasons,
            )
        )
    return out


def _safe(fn: Any) -> Any:
    """Run one branch; anything but a FatalError becomes a failure value, not an exception."""
    try:
        return fn()
    except FatalError:
        raise
    except Exception as exc:
        log.error("branch_failed", error=f"{type(exc).__name__}: {exc}")
        return _BranchFailure(f"{type(exc).__name__}: {exc}")


def _tally(results: list[LlmResult[Any]]) -> dict[str, int | float]:
    return {
        "calls": sum(r.calls for r in results),
        "cache_hits": sum(1 for r in results if r.cache_hit),
        "retries": sum(r.retries for r in results),
        "fallbacks": sum(r.fallbacks for r in results),
        "repairs": sum(r.repairs for r in results),
        "input_tokens": sum(r.input_tokens for r in results if not r.cache_hit),
        "output_tokens": sum(r.output_tokens for r in results if not r.cache_hit),
        "cost_usd": sum(r.cost_usd for r in results),
        "needs_review_answers": sum(1 for r in results if not r.ok),
    }


def run_evaluation(
    session: Session,
    settings: Settings,
    tender_id: str,
    rebuild_criteria: bool = False,
    progress: Progress | None = None,
) -> RunSummary:
    """Evaluate every bid of a tender. The caller owns the transaction (commit afterwards).

    ``progress(step, bid_id, state)`` is called from the calling thread as the run advances, so a
    UI can show it; it never affects the result.
    """
    notify: Progress = progress or (lambda step, bid, state: None)
    record = RunRecord(tender_id=tender_id, config_snapshot=settings.snapshot())
    lock = threading.RLock()
    recorder = SessionRecorder(session, tender_id, record.run_id, lock)
    started = time.perf_counter()
    timings: dict[str, float] = {}
    results: list[LlmResult[Any]] = []
    outcomes: list[BidOutcome] = []
    counters = {"whole_bid_searches": 0, "bids_failed": 0}

    try:
        with log_context(run_id=record.run_id, tender_id=tender_id):
            rfp, bids = _load_documents(session, tender_id)
            recorder.audit(
                "run_started",
                {"bids": [b.bid_id for b in bids], "offline": settings.offline,
                 "prompts": list(prompts_used(settings))},
            )

            vault = PiiVault(session, tender_id, settings)
            tokenised_rfp = vault.tokenise_document(rfp)
            tokenised_bids = {b.bid_id or b.id: vault.tokenise_document(b) for b in bids}

            providers = build_providers(settings)
            runner = LlmRunner(
                settings, ProviderChain(providers, settings), recorder=recorder,
                cache=ResponseCache(session, tender_id, lock), pii_guard=vault.leaks,
                tender_id=tender_id, run_id=record.run_id,
            )
            record.model_ids = [f"{p.name}:{p.model_id}" for p in providers]

            criteria = _criteria(
                session, settings, runner, tokenised_rfp, tender_id, rebuild_criteria,
                recorder, results, timings,
            )

            notify("criteria", None, "done")
            for bid_id, doc in tokenised_bids.items():
                notify("bid", bid_id, "started")
                outcome = _evaluate_bid(
                    session, settings, runner, criteria, doc, tender_id, bid_id, recorder,
                    results, counters, timings,
                )
                outcomes.append(outcome)
                notify("bid", bid_id, "finished")

            notify("risk", None, "started")
            prices = _risk_phase(
                session, settings, runner, criteria, tokenised_bids, outcomes, tender_id,
                recorder, results, timings,
            )
            notify("risk", None, "done")
    except FatalError as exc:
        # keep the reason in the audit trail even though the caller's transaction will roll back
        audit.append_event(
            session, tender_id, "run_failed",
            {"run_id": record.run_id, "error": type(exc).__name__, "reason": exc.message[:300]},
        )
        session.commit()
        raise

    tally = _tally(results)
    record.finished_at = datetime.now(UTC)
    record.timings_s = {**timings, "total": round(time.perf_counter() - started, 2)}
    record.token_usage = {
        "input": int(tally["input_tokens"]), "output": int(tally["output_tokens"]),
    }
    record.cost_estimate_usd = float(tally["cost_usd"])
    record.prompt_versions = _prompt_versions(settings)
    all_counters = {**{k: int(v) for k, v in tally.items() if k != "cost_usd"}, **counters}
    repo.save_run(
        session, record,
        {"counters": all_counters, "prices": prices,
         "bids": {o.bid_id: {"status": o.status, "errors": o.errors, "needs_review": o.needs_review}
                  for o in outcomes}},
    )
    recorder.audit(
        "run_finished",
        {"bids": {o.bid_id: o.status for o in outcomes}, "counters": all_counters,
         "seconds": record.timings_s["total"]},
    )
    return RunSummary(record, criteria, outcomes, all_counters)


def prepare_criteria(
    session: Session, settings: Settings, tender_id: str, rebuild: bool = False
) -> CriteriaSet:
    """Build (or load) only the criteria set, so an officer can edit it before bids are run."""
    run_id = new_id("run")
    lock = threading.RLock()
    recorder = SessionRecorder(session, tender_id, run_id, lock)
    rfps = repo.list_documents(session, tender_id, DocumentRole.RFP)
    if len(rfps) != 1:
        raise DataError(
            f"tender {tender_id} needs exactly one RFP document, found {len(rfps)}; "
            "ingest it with `tenderlens ingest --role rfp`"
        )
    try:
        with log_context(run_id=run_id, tender_id=tender_id):
            vault = PiiVault(session, tender_id, settings)
            rfp = vault.tokenise_document(rfps[0])
            runner = LlmRunner(
                settings, ProviderChain(build_providers(settings), settings), recorder=recorder,
                cache=ResponseCache(session, tender_id, lock), pii_guard=vault.leaks,
                tender_id=tender_id, run_id=run_id,
            )
            return _criteria(
                session, settings, runner, rfp, tender_id, rebuild, recorder, [], {}
            )
    except FatalError as exc:
        audit.append_event(
            session, tender_id, "criteria_failed",
            {"run_id": run_id, "error": type(exc).__name__, "reason": exc.message[:300]},
        )
        session.commit()
        raise


def _risk_phase(
    session: Session, settings: Settings, runner: LlmRunner, criteria: CriteriaSet,
    docs: dict[str, Document], outcomes: list[BidOutcome], tender_id: str,
    recorder: SessionRecorder, results: list[LlmResult[Any]], timings: dict[str, float],
) -> dict[str, float]:
    """Risk review (spec §6.9): per bid in isolation, then price statistics across all bids.

    Returns the stated total price per bid (for the memo). A bid whose review fails keeps its
    compliance and score findings; the failure is recorded on the outcome and nothing is dropped
    silently.
    """
    began = time.perf_counter()
    per_bid: dict[str, list[RiskFlag]] = {}
    facts_by_bid: dict[str, BidFacts] = {}
    for outcome in outcomes:
        bid_id = outcome.bid_id
        with log_context(bid_id=bid_id):
            out = _safe(
                partial(
                    review_bid, runner, docs[bid_id], criteria, outcome.compliance, settings,
                    tender_id, bid_id,
                )
            )
        if isinstance(out, _BranchFailure):
            outcome.errors.append(f"risk review: {out.error}")
            per_bid[bid_id] = []
        else:
            results.extend(out.results)
            outcome.errors.extend(f"risk review: {e}" for e in out.errors)
            per_bid[bid_id] = out.risks
            if out.facts is not None:
                facts_by_bid[bid_id] = out.facts
        if any(e.startswith("risk review") for e in outcome.errors) and outcome.status == "OK":
            outcome.status = "PARTIAL"

    prices = {
        b: f.stated_total for b, f in facts_by_bid.items() if f.stated_total is not None
    }
    stats = price_statistics(prices, settings.price_deviation_pct)
    for risk in price_outlier_risks(stats, facts_by_bid, docs, settings, tender_id):
        per_bid[risk.bid_id].append(risk)

    with recorder.lock:
        for bid_id, risks in per_bid.items():
            repo.replace_risks(session, tender_id, bid_id, risks)
    for bid_id, risks in per_bid.items():
        recorder.audit(
            "risks_reviewed",
            {"bid_id": bid_id, "risks": [{"type": r.type.value, "source": r.source.value,
                                          "status": r.status.value} for r in risks]},
        )
    timings["risk"] = round(time.perf_counter() - began, 2)
    return prices


def _prompt_versions(settings: Settings) -> dict[str, str]:
    from tenderlens.llm.prompting import load_prompt

    return {pid: str(load_prompt(pid).version) for pid in prompts_used(settings)}


def _criteria(
    session: Session, settings: Settings, runner: LlmRunner, rfp: Document, tender_id: str,
    rebuild: bool, recorder: SessionRecorder, results: list[LlmResult[Any]],
    timings: dict[str, float],
) -> CriteriaSet:
    existing = None if rebuild else repo.latest_criteria_set(session, tender_id)
    if existing is not None:
        recorder.audit("criteria_loaded", {"version": existing.version})
        return existing
    began = time.perf_counter()
    previous = repo.latest_criteria_set(session, tender_id)
    criteria, result = build_criteria(runner, rfp, tender_id, settings)
    criteria = criteria.model_copy(update={"version": (previous.version + 1) if previous else 1})
    repo.save_criteria_set(session, criteria)
    results.append(result)
    timings["criteria"] = round(time.perf_counter() - began, 2)
    recorder.audit(
        "criteria_built",
        {"version": criteria.version, "mandatory": len(criteria.mandatory),
         "weighted": len(criteria.weighted),
         "bid_deadline": criteria.bid_deadline.isoformat() if criteria.bid_deadline else None},
    )
    return criteria


def _evaluate_bid(
    session: Session, settings: Settings, runner: LlmRunner, criteria: CriteriaSet, doc: Document,
    tender_id: str, bid_id: str, recorder: SessionRecorder, results: list[LlmResult[Any]],
    counters: dict[str, int], timings: dict[str, float],
) -> BidOutcome:
    began = time.perf_counter()
    recorder.audit("bid_started", {"bid_id": bid_id})
    with log_context(bid_id=bid_id):
        try:
            branches = RunnableParallel(
                compliance=RunnableLambda(
                    lambda _: _safe(
                        lambda: check_compliance(runner, doc, criteria, settings, tender_id, bid_id)
                    )
                ),
                scoring=RunnableLambda(
                    lambda _: _safe(
                        lambda: score_bid(runner, doc, criteria, settings, tender_id, bid_id)
                    )
                ),
            )
            out = branches.invoke({})
        except FatalError:
            raise
        except Exception as exc:  # per-bid isolation: nothing here may stop the other bids
            out = {
                "compliance": _BranchFailure(f"{type(exc).__name__}: {exc}"),
                "scoring": _BranchFailure(f"{type(exc).__name__}: {exc}"),
            }

    outcome = BidOutcome(bid_id=bid_id, status="OK")
    comp, scor = out["compliance"], out["scoring"]
    if isinstance(comp, StepOutput):
        outcome.compliance = comp.findings
        results.extend(comp.results)
        counters["whole_bid_searches"] += comp.whole_bid_searches
    else:
        outcome.errors.append(f"compliance: {comp.error}")
        outcome.compliance = _placeholder_compliance(
            criteria, settings, tender_id, bid_id, comp.error
        )
    if isinstance(scor, ScoringOutput):
        outcome.scores = scor.findings
        results.extend(scor.results)
    else:
        outcome.errors.append(f"scoring: {scor.error}")
        outcome.scores = _placeholder_scores(criteria, settings, tender_id, bid_id, scor.error)
    failed = sum(isinstance(x, _BranchFailure) for x in (comp, scor))
    outcome.status = "OK" if failed == 0 else ("PARTIAL" if failed == 1 else "FAILED")
    if failed:
        counters["bids_failed"] += 1
    outcome.seconds = round(time.perf_counter() - began, 2)
    timings[bid_id] = outcome.seconds

    with recorder.lock:  # one short write phase, back on this thread
        repo.replace_findings(session, tender_id, bid_id, repo.COMPLIANCE, outcome.compliance)
        repo.replace_findings(session, tender_id, bid_id, repo.SCORE, outcome.scores)
    recorder.audit(
        "bid_finished",
        {"bid_id": bid_id, "status": outcome.status, "needs_review": outcome.needs_review,
         "compliance": len(outcome.compliance), "scores": len(outcome.scores),
         "errors": outcome.errors, "seconds": outcome.seconds},
    )
    if failed:
        recorder.audit("bid_failed", {"bid_id": bid_id, "errors": outcome.errors})
    return outcome

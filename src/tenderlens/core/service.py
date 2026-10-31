"""Service layer shared by the CLI, the API and the UI (spec §14).

Everything an officer can do that changes state goes through here, so the rules live once:
an override needs a reason, a decision is written to the stored finding, the overrides table and
the hash-chained audit trail, and criteria edits create a new version.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import ValidationError
from rapidfuzz import fuzz
from sqlmodel import Session, col, select

from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    DocumentRole,
    FindingStatus,
    Override,
    PageSource,
    RiskFlag,
    ScoreFinding,
    Verdict,
)
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit, repo
from tenderlens.store.db import MetricRow

DISMISSED = "DISMISSED"
_KIND_ORDER = {repo.COMPLIANCE: 0, repo.RISK: 1, repo.SCORE: 2}
_EDITABLE = {
    "mandatory": ("name", "description"),
    "weighted": ("name", "description", "weight", "max_score", "scoring_guidance"),
}


class Action(StrEnum):
    APPROVE = "APPROVE"
    OVERRIDE = "OVERRIDE"


@dataclass(frozen=True)
class DecisionResult:
    item_id: str
    kind: str
    bid_id: str
    status: FindingStatus
    old_value: str
    new_value: str
    override_id: str | None = None


@dataclass(frozen=True)
class ReviewEntry:
    item_id: str
    kind: str  # COMPLIANCE | SCORE | RISK
    bid_id: str
    label: str  # requirement id, criterion id or risk type
    reasons: tuple[str, ...]


@dataclass
class RunHealth:
    run_id: str | None = None
    models: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)
    per_step: dict[str, dict[str, float]] = field(default_factory=dict)
    totals: dict[str, float] = field(default_factory=dict)
    cache_hit_rate: float | None = None
    needs_review_pct: float | None = None
    findings: int = 0
    ocr_pages: int = 0
    ocr_mean_confidence: float | None = None


# ----------------------------------------------------------------------------- decisions
def _current_value(kind: str, item: repo.ReviewItem) -> str:
    if isinstance(item, ComplianceFinding):
        return item.verdict.value if item.verdict else ""
    if isinstance(item, ScoreFinding):
        return "" if item.score is None else str(item.score)
    return item.status.value


def _label(item: repo.ReviewItem) -> str:
    if isinstance(item, ComplianceFinding):
        return item.item_id
    if isinstance(item, ScoreFinding):
        return item.criterion_id
    return item.type.value


def _new_value(item: repo.ReviewItem, raw: str | None) -> str:
    """Check the officer's replacement value for the kind of item; return its stored form."""
    value = (raw or "").strip()
    if isinstance(item, ComplianceFinding):
        try:
            return Verdict(value.upper()).value
        except ValueError:
            raise DataError(
                f"a compliance verdict must be one of {[v.value for v in Verdict]}, got {raw!r}"
            ) from None
    if isinstance(item, ScoreFinding):
        try:
            score = int(value)
        except ValueError:
            raise DataError(f"a score must be a whole number, got {raw!r}") from None
        if not 0 <= score <= item.max_score:
            raise DataError(f"a score must be between 0 and {item.max_score}, got {score}")
        return str(score)
    if value.upper() != DISMISSED:
        raise DataError(f"a risk can be overridden only by dismissing it ({DISMISSED})")
    return DISMISSED


def decide(
    session: Session,
    settings: Settings,
    item_id: str,
    action: Action,
    officer: str,
    reason: str = "",
    new_value: str | None = None,
) -> DecisionResult:
    """Approve or override one finding or risk (spec principle 2: the human decides).

    An override needs a reason and a new value; an approval needs a value to approve (a finding the
    system could not answer must be overridden with the officer's value). The decision is stored on
    the finding, in the overrides table and in the audit trail.
    """
    if not officer.strip():
        raise DataError("the officer's name is required")
    found = repo.get_item(session, item_id)
    if found is None:
        raise DataError(f"unknown finding or risk: {item_id}")
    kind, item = found
    old = _current_value(kind, item)
    tender_id = item.tender_id
    label = _label(item)
    base = {
        "item_id": item_id, "kind": kind, "bid_id": item.bid_id, "item": label,
        "officer": officer.strip(), "old_value": old, "previous_status": item.status.value,
    }

    if action is Action.APPROVE:
        if not isinstance(item, RiskFlag) and not old:
            raise DataError(
                f"{item_id} has no answer to approve (the system could not produce one); "
                "override it with your own value and a reason"
            )
        item = item.model_copy(update={"status": FindingStatus.APPROVED})
        repo.save_item(session, kind, item)
        audit.append_event(session, tender_id, "finding_approved", base)
        return DecisionResult(item_id, kind, item.bid_id, item.status, old, old)

    if not reason.strip():
        raise DataError("an override requires a reason")
    new = _new_value(item, new_value)
    if new == old and not isinstance(item, RiskFlag):
        raise DataError("the new value is the current value; approve the finding instead")
    update: dict[str, Any] = {"status": FindingStatus.OVERRIDDEN}
    if isinstance(item, ComplianceFinding):
        update["verdict"] = Verdict(new)
    elif isinstance(item, ScoreFinding):
        update["score"] = int(new)
    item = item.model_copy(update=update)
    override = Override(
        finding_id=item_id, officer=officer.strip(), old_value=old, new_value=new,
        reason=reason.strip(),
    )
    repo.save_item(session, kind, item)
    repo.add_override(session, tender_id, override)
    # the audit trail keeps tokenised text only; the stored override keeps what the officer typed
    safe_reason = PiiVault(session, tender_id, settings).tokenise(override.reason)
    audit.append_event(
        session, tender_id, "finding_overridden",
        {**base, "new_value": new, "reason": safe_reason, "override_id": override.id},
    )
    return DecisionResult(item_id, kind, item.bid_id, item.status, old, new, override.id)


def review_queue(session: Session, tender_id: str) -> list[ReviewEntry]:
    """Everything waiting for a human, grouped by kind then bid id (never by score or price)."""
    entries: list[ReviewEntry] = []
    for compliance in repo.list_compliance(session, tender_id):
        if compliance.status is FindingStatus.NEEDS_REVIEW:
            entries.append(
                ReviewEntry(
                    compliance.id, repo.COMPLIANCE, compliance.bid_id, compliance.item_id,
                    tuple(compliance.review_reasons),
                )
            )
    for risk in repo.list_risks(session, tender_id):
        if risk.status is FindingStatus.NEEDS_REVIEW:
            entries.append(
                ReviewEntry(risk.id, repo.RISK, risk.bid_id, risk.type.value,
                            tuple(risk.review_reasons))
            )
    for score in repo.list_scores(session, tender_id):
        if score.status is FindingStatus.NEEDS_REVIEW:
            entries.append(
                ReviewEntry(score.id, repo.SCORE, score.bid_id, score.criterion_id,
                            tuple(score.review_reasons))
            )
    return sorted(entries, key=lambda e: (_KIND_ORDER[e.kind], e.bid_id, e.label))


# ----------------------------------------------------------------------------- criteria
def edit_criteria(
    session: Session,
    tender_id: str,
    officer: str,
    edits: Mapping[str, Mapping[str, Any]],
    bid_deadline: date | None = None,
) -> CriteriaSet:
    """Save an officer's edits as a new version of the criteria set (spec §6.2).

    ``edits`` maps a requirement or criterion id to the fields to change. The weights must still
    sum to 100. Nothing is re-evaluated: run the evaluation again afterwards.
    """
    if not officer.strip():
        raise DataError("the officer's name is required")
    current = repo.latest_criteria_set(session, tender_id)
    if current is None:
        raise DataError(f"tender {tender_id} has no criteria yet")
    data = current.model_dump(mode="json")
    changes: dict[str, dict[str, Any]] = {}
    known = {
        **{m["id"]: ("mandatory", m) for m in data["mandatory"]},
        **{c["id"]: ("weighted", c) for c in data["weighted"]},
    }
    for item_id, fields in edits.items():
        if item_id not in known:
            raise DataError(f"unknown requirement or criterion: {item_id}")
        group, entry = known[item_id]
        for name, value in fields.items():
            if name not in _EDITABLE[group]:
                raise DataError(f"{name} cannot be edited on {item_id}")
            if entry[name] != value:
                changes.setdefault(item_id, {})[name] = [entry[name], value]
                entry[name] = value
    if bid_deadline is not None and bid_deadline != current.bid_deadline:
        before = str(current.bid_deadline) if current.bid_deadline else None
        changes["bid_deadline"] = {"value": [before, str(bid_deadline)]}
        data["bid_deadline"] = bid_deadline.isoformat()
    if not changes:
        return current
    data["version"] = current.version + 1
    try:
        edited = CriteriaSet.model_validate(data)
    except ValidationError as exc:
        raise DataError(
            "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
        ) from exc
    repo.save_criteria_set(session, edited)
    audit.append_event(
        session, tender_id, "criteria_edited",
        {"officer": officer.strip(), "from_version": current.version,
         "to_version": edited.version, "changes": changes},
    )
    return edited


# ----------------------------------------------------------------------------- display helpers
def rehydrator(session: Session, settings: Settings, tender_id: str) -> Callable[[str], str]:
    """Restore PII tokens for display (UI, exports); never for anything sent to a model."""
    return PiiVault(session, tender_id, settings).rehydrate


def locate_quote(text: str, quote: str) -> tuple[int, int] | None:
    """Where a quote sits in a page's display text (exact, else best fuzzy alignment)."""
    if not quote.strip():
        return None
    at = text.find(quote)
    if at >= 0:
        return at, at + len(quote)
    alignment = fuzz.partial_ratio_alignment(quote, text)
    if alignment is None or alignment.score < 70:
        return None
    return alignment.dest_start, alignment.dest_end


def run_health(session: Session, tender_id: str) -> RunHealth:
    """The 'Run health' panel (spec §10): latency, tokens, cost, retries, cache, review share."""
    health = RunHealth()
    docs = repo.list_documents(session, tender_id, DocumentRole.BID)
    ocr = [p for d in docs for p in d.pages if p.source is PageSource.OCR]
    confidences = [p.ocr_confidence for p in ocr if p.ocr_confidence is not None]
    health.ocr_pages = len(ocr)
    health.ocr_mean_confidence = round(statistics.fmean(confidences), 1) if confidences else None

    items: list[repo.ReviewItem] = [
        *repo.list_compliance(session, tender_id),
        *repo.list_scores(session, tender_id),
        *repo.list_risks(session, tender_id),
    ]
    health.findings = len(items)
    if items:
        waiting = sum(1 for i in items if i.status is FindingStatus.NEEDS_REVIEW)
        health.needs_review_pct = round(100 * waiting / len(items), 1)

    runs = repo.list_runs(session, tender_id)
    if not runs:
        return health
    latest = runs[-1]
    health.run_id = str(latest["run_id"])
    health.models = [str(m) for m in latest.get("model_ids", [])]
    health.seconds = {str(k): float(v) for k, v in dict(latest.get("timings_s", {})).items()}
    counters = {str(k): int(v) for k, v in dict(latest.get("counters", {})).items()}
    health.totals = {
        **{k: float(v) for k, v in counters.items()},
        "input_tokens": float(dict(latest.get("token_usage", {})).get("input", 0)),
        "output_tokens": float(dict(latest.get("token_usage", {})).get("output", 0)),
        "cost_usd": float(latest.get("cost_estimate_usd", 0.0)),
    }

    rows = session.exec(select(MetricRow).where(col(MetricRow.run_id) == health.run_id)).all()
    grouped: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        grouped[str(row.labels.get("step", "-"))][row.name].append(row.value)
    for step, names in sorted(grouped.items()):
        latencies = names.get("llm_latency_s", [])
        health.per_step[step] = {
            "calls": float(len(latencies)),
            "latency_mean_s": round(statistics.fmean(latencies), 2) if latencies else 0.0,
            "latency_max_s": round(max(latencies), 2) if latencies else 0.0,
            "input_tokens": sum(names.get("llm_input_tokens", [])),
            "output_tokens": sum(names.get("llm_output_tokens", [])),
            "retries": sum(names.get("llm_retries", [])),
            "fallbacks": sum(names.get("llm_fallbacks", [])),
            "repairs": sum(names.get("llm_repairs", [])),
        }
    hits = [v for names in grouped.values() for v in names.get("llm_cache_hit", [])]
    health.cache_hit_rate = round(100 * statistics.fmean(hits), 1) if hits else None
    return health


def tender_summary(session: Session, tender_id: str) -> dict[str, Any]:
    """Counts the UI shows on its first screen."""
    tender = repo.get_tender(session, tender_id)
    if tender is None:
        raise DataError(f"unknown tender: {tender_id}")
    docs = repo.list_documents(session, tender_id)
    criteria = repo.latest_criteria_set(session, tender_id)
    return {
        "id": tender.id,
        "name": tender.name,
        "rfp": [d.filename for d in docs if d.role is DocumentRole.RFP],
        "bids": sorted((d.bid_id or d.id) for d in docs if d.role is DocumentRole.BID),
        "criteria_version": criteria.version if criteria else None,
        "runs": len(repo.list_runs(session, tender_id)),
        "waiting": len(review_queue(session, tender_id)),
    }

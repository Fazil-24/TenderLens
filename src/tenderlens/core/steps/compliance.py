"""Compliance checker (spec §6.5): one verdict per mandatory item and bid.

For each item the model sees the most relevant pages of the bid (BM25, English and Arabic terms).
`NOT_FOUND` is not `FAIL`, and it is only accepted after the whole bid has been searched: a first
`NOT_FOUND` on the retrieved pages triggers a second pass over every page, which is how an item
that sits in an appendix is found. Citations are verified by code; routing decides what needs a
human.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tenderlens.config import Settings
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    Document,
    MandatoryItem,
    Verdict,
)
from tenderlens.core.retrieval import SectionIndex, format_passages
from tenderlens.core.routing import route
from tenderlens.core.steps.schemas import ComplianceAnswer, ComplianceBatch
from tenderlens.core.verify.citations import Citation, citation_errors, verify_citations
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.runner import LlmResult, LlmRunner

STEP = "compliance"
SCOPE_RETRIEVED = "the most relevant pages of the bid"
SCOPE_WHOLE = "the whole bid (every page)"


@dataclass
class StepOutput:
    """A step's findings and the model calls that produced them (for the run record)."""

    findings: list[ComplianceFinding] = field(default_factory=list)
    results: list[LlmResult[Any]] = field(default_factory=list)
    whole_bid_searches: int = 0


def _validator(doc: Document, settings: Settings) -> Callable[[ComplianceAnswer], list[str]]:
    def check(answer: ComplianceAnswer) -> list[str]:
        errors: list[str] = []
        cited = [Citation(e.quote, e.page) for e in answer.evidence]
        if answer.verdict is Verdict.NOT_FOUND and answer.evidence:
            errors.append("NOT_FOUND must not cite evidence; remove the quotes or change verdict")
        if answer.verdict in (Verdict.PASS, Verdict.FAIL) and not answer.evidence:
            errors.append("PASS and FAIL need at least one quote; give one or answer NOT_FOUND")
        errors.extend(citation_errors(cited, doc.pages, settings.fuzzy_threshold))
        return errors

    return check


def _ask(
    runner: LlmRunner, item: MandatoryItem, deadline: str, passages_text: str, scope: str,
    doc: Document, settings: Settings, bid_id: str,
) -> LlmResult[ComplianceAnswer]:
    return runner.run(
        load_prompt("compliance_check"),
        ComplianceAnswer,
        step=STEP,
        bid_id=bid_id,
        trusted={
            "requirement_id": item.id,
            "requirement_name": item.name,
            "requirement_text": item.description,
            "bid_deadline": deadline,
            "scope": scope,
        },
        untrusted={"bid_text": passages_text},
        validators=[_validator(doc, settings)],
        max_repairs=settings.citation_repair_attempts,
    )


def _finding(
    item: MandatoryItem, result: LlmResult[ComplianceAnswer], doc: Document, settings: Settings,
    tender_id: str, bid_id: str,
) -> ComplianceFinding:
    return _build(
        item, result.value, result.ok, result.errors or ["no answer"], doc, settings, tender_id,
        bid_id,
    )


def _build(
    item: MandatoryItem, answer: ComplianceAnswer | None, ok: bool, errors: list[str],
    doc: Document, settings: Settings, tender_id: str, bid_id: str,
) -> ComplianceFinding:
    if answer is None:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=doc.pages, settings=settings, answer_errors=errors,
        )
        return ComplianceFinding(
            tender_id=tender_id, bid_id=bid_id, item_id=item.id, verdict=None, confidence=0.0,
            status=status, review_reasons=reasons, rationale="",
        )
    evidence = verify_citations(
        [Citation(e.quote, e.page) for e in answer.evidence], doc.pages, settings.fuzzy_threshold
    )
    status, reasons = route(
        confidence=answer.confidence, evidence=evidence, pages=doc.pages, settings=settings,
        answer_errors=[] if ok else errors, verdict=answer.verdict,
        needs_evidence=answer.verdict in (Verdict.PASS, Verdict.FAIL),
    )
    return ComplianceFinding(
        tender_id=tender_id, bid_id=bid_id, item_id=item.id, verdict=answer.verdict,
        evidence=evidence, confidence=answer.confidence, rationale=answer.rationale,
        status=status, review_reasons=reasons,
    )


def requirements_text(criteria: CriteriaSet) -> str:
    """The requirement list of the batched prompt (also read by the offline stand-in)."""
    return "\n\n".join(
        f"Requirement {m.id}: {m.name}\nWhat the RFP requires: {m.description}"
        for m in criteria.mandatory
    )


def _batch_validator(
    doc: Document, settings: Settings, ids: list[str]
) -> Callable[[ComplianceBatch], list[str]]:
    single = _validator(doc, settings)

    def check(batch: ComplianceBatch) -> list[str]:
        errors: list[str] = []
        given = [i.requirement_id for i in batch.items]
        missing = [i for i in ids if i not in given]
        extra = sorted({i for i in given if i not in ids})
        repeated = sorted({i for i in given if given.count(i) > 1})
        if missing:
            errors.append(f"no result for requirement(s) {missing}; give exactly one for each")
        if extra:
            errors.append(f"unknown requirement id(s) {extra}; use only {ids}")
        if repeated:
            errors.append(f"requirement(s) {repeated} appear more than once")
        for item in batch.items:
            errors.extend(f"{item.requirement_id}: {e}" for e in single(item))
        return errors

    return check


def _check_batch(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> StepOutput:
    """One call for every requirement of the bid, over the whole bid (NOT_FOUND is believable)."""
    deadline = criteria.bid_deadline.isoformat() if criteria.bid_deadline else "not stated"
    ids = [m.id for m in criteria.mandatory]
    result = runner.run(
        load_prompt("compliance_batch"),
        ComplianceBatch,
        step=STEP,
        bid_id=bid_id,
        trusted={"bid_deadline": deadline, "requirements": requirements_text(criteria)},
        untrusted={"bid_text": format_passages(SectionIndex(doc).passages)},
        validators=[_batch_validator(doc, settings, ids)],
        max_repairs=settings.repair_max_attempts,
    )
    answers = {i.requirement_id: i for i in result.value.items} if result.value else {}
    out = StepOutput(results=[result])
    for item in criteria.mandatory:
        answer = answers.get(item.id)
        errors = result.errors or [f"the model gave no result for {item.id}"]
        out.findings.append(
            _build(
                item, answer, result.ok and answer is not None, errors, doc, settings,
                tender_id, bid_id,
            )
        )
    return out


def check_compliance(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> StepOutput:
    """Verdicts for every mandatory item of one bid (``doc`` is the tokenised bid)."""
    if settings.batch_judgments:
        return _check_batch(runner, doc, criteria, settings, tender_id, bid_id)
    index = SectionIndex(doc)
    everything = index.passages
    deadline = criteria.bid_deadline.isoformat() if criteria.bid_deadline else "not stated"
    out = StepOutput()
    for item in criteria.mandatory:
        retrieved = index.search(f"{item.name} {item.description}", settings.retrieval_top_k)
        passages = retrieved or everything
        searched_all = len(passages) == len(everything)
        result = _ask(
            runner, item, deadline, format_passages(passages),
            SCOPE_WHOLE if searched_all else SCOPE_RETRIEVED, doc, settings, bid_id,
        )
        out.results.append(result)
        if (
            result.ok and result.value is not None and result.value.verdict is Verdict.NOT_FOUND
            and not searched_all
        ):
            # "Not found" is only believable after the whole bid has been searched.
            out.whole_bid_searches += 1
            result = _ask(
                runner, item, deadline, format_passages(everything), SCOPE_WHOLE, doc, settings,
                bid_id,
            )
            out.results.append(result)
        out.findings.append(_finding(item, result, doc, settings, tender_id, bid_id))
    return out

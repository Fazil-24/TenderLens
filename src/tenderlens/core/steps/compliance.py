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
from tenderlens.core.steps.schemas import ComplianceAnswer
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
    results: list[LlmResult[ComplianceAnswer]] = field(default_factory=list)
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
    answer = result.value
    if answer is None:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=doc.pages, settings=settings,
            answer_errors=result.errors or ["no answer"],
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
        answer_errors=[] if result.ok else result.errors, verdict=answer.verdict,
        needs_evidence=answer.verdict in (Verdict.PASS, Verdict.FAIL),
    )
    return ComplianceFinding(
        tender_id=tender_id, bid_id=bid_id, item_id=item.id, verdict=answer.verdict,
        evidence=evidence, confidence=answer.confidence, rationale=answer.rationale,
        status=status, review_reasons=reasons,
    )


def check_compliance(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> StepOutput:
    """Verdicts for every mandatory item of one bid (``doc`` is the tokenised bid)."""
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

"""Scoring agent (spec §6.6): one score per weighted criterion and bid.

The model scores a single criterion at a time, from the most relevant pages, with 1 to 3 verified
quotes. Totals and weights are never computed here: that is `aggregate.py` (code, not the model).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tenderlens.config import Settings
from tenderlens.core.models import CriteriaSet, Document, ScoreFinding, WeightedCriterion
from tenderlens.core.retrieval import SectionIndex, format_passages
from tenderlens.core.routing import route
from tenderlens.core.steps.schemas import ScoreAnswer, ScoreBatch
from tenderlens.core.verify.citations import Citation, citation_errors, verify_citations
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.runner import LlmResult, LlmRunner

STEP = "scoring"


@dataclass
class ScoringOutput:
    findings: list[ScoreFinding] = field(default_factory=list)
    results: list[LlmResult[Any]] = field(default_factory=list)


def _validator(
    doc: Document, criterion: WeightedCriterion, settings: Settings
) -> Callable[[ScoreAnswer], list[str]]:
    def check(answer: ScoreAnswer) -> list[str]:
        errors: list[str] = []
        if answer.score > criterion.max_score:
            errors.append(
                f"the score {answer.score} is above the maximum of {criterion.max_score}; "
                f"give an integer from 0 to {criterion.max_score}"
            )
        if answer.score > 0 and not answer.evidence:
            errors.append("a score above 0 needs 1 to 3 quotes from the bid that justify it")
        cited = [Citation(e.quote, e.page) for e in answer.evidence]
        errors.extend(citation_errors(cited, doc.pages, settings.fuzzy_threshold))
        return errors

    return check


def _finding(
    criterion: WeightedCriterion, result: LlmResult[ScoreAnswer], doc: Document,
    settings: Settings, tender_id: str, bid_id: str,
) -> ScoreFinding:
    return _build(
        criterion, result.value, result.ok, result.errors or ["no answer"], doc, settings,
        tender_id, bid_id,
    )


def _build(
    criterion: WeightedCriterion, answer: ScoreAnswer | None, ok: bool, errors: list[str],
    doc: Document, settings: Settings, tender_id: str, bid_id: str,
) -> ScoreFinding:
    if answer is None:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=doc.pages, settings=settings, answer_errors=errors,
        )
        return ScoreFinding(
            tender_id=tender_id, bid_id=bid_id, criterion_id=criterion.id, score=None,
            max_score=criterion.max_score, confidence=0.0, status=status, review_reasons=reasons,
        )
    evidence = verify_citations(
        [Citation(e.quote, e.page) for e in answer.evidence], doc.pages, settings.fuzzy_threshold
    )
    over_max = answer.score > criterion.max_score
    status, reasons = route(
        confidence=answer.confidence, evidence=evidence, pages=doc.pages, settings=settings,
        answer_errors=[] if ok else errors, needs_evidence=answer.score > 0,
    )
    return ScoreFinding(
        tender_id=tender_id, bid_id=bid_id, criterion_id=criterion.id,
        score=None if over_max else answer.score,  # an impossible score is never recorded
        max_score=criterion.max_score, evidence=evidence, strengths=answer.strengths[:3],
        gaps=answer.gaps[:3], confidence=answer.confidence, status=status, review_reasons=reasons,
    )


def criteria_text(criteria: CriteriaSet) -> str:
    """The criteria list of the batched prompt (also read by the offline stand-in)."""
    return "\n\n".join(
        f"Criterion {c.id}: {c.name}\nWhat it covers: {c.description}\n"
        f"RFP scoring guidance: {c.scoring_guidance}\nMaximum score: {c.max_score}"
        for c in criteria.weighted
    )


def _batch_validator(
    doc: Document, criteria: CriteriaSet, settings: Settings
) -> Callable[[ScoreBatch], list[str]]:
    by_id = {c.id: c for c in criteria.weighted}
    ids = list(by_id)

    def check(batch: ScoreBatch) -> list[str]:
        errors: list[str] = []
        given = [s.criterion_id for s in batch.scores]
        missing = [i for i in ids if i not in given]
        extra = sorted({i for i in given if i not in by_id})
        repeated = sorted({i for i in given if given.count(i) > 1})
        if missing:
            errors.append(f"no score for criterion(s) {missing}; give exactly one for each")
        if extra:
            errors.append(f"unknown criterion id(s) {extra}; use only {ids}")
        if repeated:
            errors.append(f"criterion(s) {repeated} appear more than once")
        for item in batch.scores:
            criterion = by_id.get(item.criterion_id)
            if criterion is not None:
                errors.extend(
                    f"{item.criterion_id}: {e}"
                    for e in _validator(doc, criterion, settings)(item)
                )
        return errors

    return check


def _score_batch(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> ScoringOutput:
    """One call for every criterion of the bid, over the whole bid."""
    result = runner.run(
        load_prompt("score_batch"),
        ScoreBatch,
        step=STEP,
        bid_id=bid_id,
        trusted={"criteria": criteria_text(criteria)},
        untrusted={"bid_text": format_passages(SectionIndex(doc).passages)},
        validators=[_batch_validator(doc, criteria, settings)],
        max_repairs=settings.repair_max_attempts,
    )
    answers = {s.criterion_id: s for s in result.value.scores} if result.value else {}
    out = ScoringOutput(results=[result])
    for criterion in criteria.weighted:
        answer = answers.get(criterion.id)
        errors = result.errors or [f"the model gave no score for {criterion.id}"]
        out.findings.append(
            _build(
                criterion, answer, result.ok and answer is not None, errors, doc, settings,
                tender_id, bid_id,
            )
        )
    return out


def score_bid(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> ScoringOutput:
    """Scores for every weighted criterion of one bid (``doc`` is the tokenised bid)."""
    if settings.batch_judgments:
        return _score_batch(runner, doc, criteria, settings, tender_id, bid_id)
    index = SectionIndex(doc)
    out = ScoringOutput()
    for criterion in criteria.weighted:
        query = f"{criterion.name} {criterion.description}"
        passages = index.search(query, settings.retrieval_top_k) or index.passages
        result = runner.run(
            load_prompt("score_criterion"),
            ScoreAnswer,
            step=STEP,
            bid_id=bid_id,
            trusted={
                "criterion_id": criterion.id,
                "criterion_name": criterion.name,
                "criterion_description": criterion.description,
                "scoring_guidance": criterion.scoring_guidance,
                "max_score": str(criterion.max_score),
            },
            untrusted={"bid_text": format_passages(passages)},
            validators=[_validator(doc, criterion, settings)],
            max_repairs=settings.citation_repair_attempts,
        )
        out.results.append(result)
        out.findings.append(_finding(criterion, result, doc, settings, tender_id, bid_id))
    return out

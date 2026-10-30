"""Scoring agent (spec §6.6): one score per weighted criterion and bid.

The model scores a single criterion at a time, from the most relevant pages, with 1 to 3 verified
quotes. Totals and weights are never computed here: that is `aggregate.py` (code, not the model).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from tenderlens.config import Settings
from tenderlens.core.models import CriteriaSet, Document, ScoreFinding, WeightedCriterion
from tenderlens.core.retrieval import SectionIndex, format_passages
from tenderlens.core.routing import route
from tenderlens.core.steps.schemas import ScoreAnswer
from tenderlens.core.verify.citations import Citation, citation_errors, verify_citations
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.runner import LlmResult, LlmRunner

STEP = "scoring"


@dataclass
class ScoringOutput:
    findings: list[ScoreFinding] = field(default_factory=list)
    results: list[LlmResult[ScoreAnswer]] = field(default_factory=list)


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
    answer = result.value
    if answer is None:
        status, reasons = route(
            confidence=0.0, evidence=[], pages=doc.pages, settings=settings,
            answer_errors=result.errors or ["no answer"],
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
        answer_errors=[] if result.ok else result.errors,
        needs_evidence=answer.score > 0,
    )
    return ScoreFinding(
        tender_id=tender_id, bid_id=bid_id, criterion_id=criterion.id,
        score=None if over_max else answer.score,  # an impossible score is never recorded
        max_score=criterion.max_score, evidence=evidence, strengths=answer.strengths[:3],
        gaps=answer.gaps[:3], confidence=answer.confidence, status=status, review_reasons=reasons,
    )


def score_bid(
    runner: LlmRunner, doc: Document, criteria: CriteriaSet, settings: Settings,
    tender_id: str, bid_id: str,
) -> ScoringOutput:
    """Scores for every weighted criterion of one bid (``doc`` is the tokenised bid)."""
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

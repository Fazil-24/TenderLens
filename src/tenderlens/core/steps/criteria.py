"""Criteria builder (spec §6.4): RFP -> mandatory items and weighted criteria, each with a source.

The model reads the (tokenised) RFP and returns a draft. Code checks it: weights sum to 100, ids
are unique, scores are positive, every source quote really is on the cited RFP page, the
deadline is a date. Anything wrong goes through the repair loop (up to two repairs); if the
model still cannot produce a valid set the run stops, because nothing can be evaluated without
criteria. The officer can edit the set before bids are evaluated; each edit is a new version.
"""

from __future__ import annotations

from datetime import date

from tenderlens.config import Settings
from tenderlens.core.errors import FatalError
from tenderlens.core.models import (
    CriteriaSet,
    Document,
    Evidence,
    MandatoryItem,
    WeightedCriterion,
)
from tenderlens.core.steps.schemas import CriteriaDraft
from tenderlens.core.verify.citations import Citation, citation_errors, verify_citations
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.runner import LlmResult, LlmRunner

STEP = "criteria"
_WEIGHT_TOLERANCE = 1e-6


def document_text(doc: Document) -> str:
    """Whole document, each page under its label (this goes inside the untrusted data block)."""
    return "\n\n".join(f"[Page {p.number}]\n{p.text}" for p in doc.pages)


def _parse_deadline(text: str) -> date | None:
    if not text.strip():
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def draft_errors(draft: CriteriaDraft, rfp: Document, settings: Settings) -> list[str]:
    """Everything the model got wrong, as messages it can act on (empty = valid)."""
    errors: list[str] = []
    if not draft.mandatory:
        errors.append("no mandatory requirements were listed")
    if not draft.weighted:
        errors.append("no weighted criteria were listed")
    ids = [m.id for m in draft.mandatory] + [c.id for c in draft.weighted]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        errors.append(f"ids must be unique; repeated: {duplicates}")
    total = sum(c.weight for c in draft.weighted)
    if draft.weighted and abs(total - 100.0) > _WEIGHT_TOLERANCE:
        errors.append(
            f"the weights add up to {total:g}, but they must add up to exactly 100; "
            "re-read the weights in the RFP and correct them"
        )
    if draft.bid_deadline.strip() and _parse_deadline(draft.bid_deadline) is None:
        errors.append(f'bid_deadline "{draft.bid_deadline}" is not a date in yyyy-mm-dd form')
    sources = [(m.id, m.source) for m in draft.mandatory]
    sources += [(c.id, c.source) for c in draft.weighted]
    for item_id, source in sources:
        problems = citation_errors(
            [Citation(source.quote, source.page)], rfp.pages, settings.fuzzy_threshold
        )
        errors.extend(f"source of {item_id}: {p}" for p in problems)
    return errors


def to_criteria_set(
    draft: CriteriaDraft, rfp: Document, tender_id: str, settings: Settings, version: int = 1
) -> CriteriaSet:
    def evidence(quote: str, page: int) -> Evidence:
        (item,) = verify_citations([Citation(quote, page)], rfp.pages, settings.fuzzy_threshold)
        return item

    return CriteriaSet(
        tender_id=tender_id,
        version=version,
        bid_deadline=_parse_deadline(draft.bid_deadline),
        mandatory=[
            MandatoryItem(
                id=m.id, name=m.name, description=m.description,
                source=evidence(m.source.quote, m.source.page),
            )
            for m in draft.mandatory
        ],
        weighted=[
            WeightedCriterion(
                id=c.id, name=c.name, description=c.description, weight=c.weight,
                max_score=c.max_score, scoring_guidance=c.scoring_guidance,
                source=evidence(c.source.quote, c.source.page),
            )
            for c in draft.weighted
        ],
    )


def build_criteria(
    runner: LlmRunner, rfp: Document, tender_id: str, settings: Settings
) -> tuple[CriteriaSet, LlmResult[CriteriaDraft]]:
    """Ask the model for the criteria set; ``FatalError`` if it cannot produce a valid one."""
    result = runner.run(
        load_prompt("criteria_extract"),
        CriteriaDraft,
        step=STEP,
        untrusted={"rfp_text": document_text(rfp)},
        validators=[lambda draft: draft_errors(draft, rfp, settings)],
    )
    if not result.ok or result.value is None:
        raise FatalError(
            "the evaluation criteria could not be extracted from the RFP: "
            + "; ".join(result.errors)[:600]
        )
    return to_criteria_set(result.value, rfp, tender_id, settings), result

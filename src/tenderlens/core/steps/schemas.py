"""What the LLM returns at each judgment point (spec §7: parsed with structured output).

These are the model-facing parts of the domain models. Fields the code owns (ids, status,
verification of citations, review reasons) are deliberately not here: the model never decides
them.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from tenderlens.core.models import Verdict


class CitationOut(BaseModel):
    quote: str = Field(description="Text copied word for word from the page")
    page: int = Field(ge=1, description="The page number the quote is on")


class ComplianceAnswer(BaseModel):
    verdict: Verdict = Field(
        description="PASS: clearly met. FAIL: the bid shows it is not met. "
        "NOT_FOUND: nothing relevant in the text."
    )
    evidence: list[CitationOut] = Field(
        default_factory=list,
        description="1 to 3 quotes for PASS or FAIL; none for NOT_FOUND",
        max_length=3,
    )
    confidence: float = Field(ge=0, le=1, description="0 to 1: how sure you are of the verdict")
    rationale: str = Field(description="One or two sentences explaining the verdict")


class ScoreAnswer(BaseModel):
    score: int = Field(ge=0, description="Integer from 0 to the maximum score")
    evidence: list[CitationOut] = Field(
        default_factory=list,
        description="1 to 3 quotes that justify the score; none only if the score is 0",
        max_length=3,
    )
    strengths: list[str] = Field(default_factory=list, description="Short phrases")
    gaps: list[str] = Field(default_factory=list, description="Short phrases")
    confidence: float = Field(ge=0, le=1, description="0 to 1: how sure you are of the score")


class ComplianceItem(ComplianceAnswer):
    requirement_id: str = Field(description="The requirement id from the task, e.g. M1")


class ComplianceBatch(BaseModel):
    """One answer per mandatory requirement, from a single call (``batch_judgments``)."""

    items: list[ComplianceItem]


class ScoreItem(ScoreAnswer):
    criterion_id: str = Field(description="The criterion id from the task, e.g. T1")


class ScoreBatch(BaseModel):
    """One score per weighted criterion, from a single call (``batch_judgments``)."""

    scores: list[ScoreItem]


class MandatoryDraft(BaseModel):
    id: str = Field(description="The requirement id used in the RFP, e.g. M1")
    name: str
    description: str = Field(description="What the bidder must provide, in the RFP's words")
    source: CitationOut = Field(description="Quote and page in the RFP where it is stated")


class WeightedDraft(BaseModel):
    id: str = Field(description="The criterion id used in the RFP, e.g. T1")
    name: str
    description: str
    weight: float = Field(gt=0, description="Percentage weight; all weights sum to 100")
    max_score: int = Field(gt=0, description="Maximum score for this criterion")
    scoring_guidance: str = Field(description="How the RFP says to score it")
    source: CitationOut = Field(description="Quote and page in the RFP where it is stated")


class CriteriaDraft(BaseModel):
    bid_deadline: str = Field(
        description="The bid submission deadline as yyyy-mm-dd, or an empty string if not stated"
    )
    mandatory: list[MandatoryDraft]
    weighted: list[WeightedDraft]


# ----------------------------------------------------------------------------- risk and memo
class PriceLine(BaseModel):
    description: str
    quantity: float
    unit_price: float
    line_total: float


class DocumentFact(BaseModel):
    kind: Literal["TRADE_LICENCE", "ICV_CERTIFICATE", "BID_BOND"]
    expiry_date: str = Field(
        description="Expiry or validity date as yyyy-mm-dd, or an empty string if none is shown"
    )
    quote: str = Field(description="The line of the bid that shows the date, copied exactly")
    page: int = Field(ge=1)


class BidFacts(BaseModel):
    """Numbers and dates read from a bid. Code, not the model, does every calculation on them."""

    currency: str = Field(description="Currency of the price schedule, e.g. AED")
    price_page: int = Field(ge=0, description="Page of the price schedule, 0 if there is none")
    price_lines: list[PriceLine] = Field(default_factory=list)
    stated_total: float | None = Field(
        default=None, description="The total bid price as the bid states it, excluding VAT"
    )
    total_quote: str = Field(default="", description="The line that states the total, exactly")
    documents: list[DocumentFact] = Field(default_factory=list)


class RiskItem(BaseModel):
    type: Literal["CONTRADICTION", "VAGUE_COMMITMENT"]
    severity: Literal["LOW", "MEDIUM", "HIGH"]
    description: str = Field(description="One or two factual sentences; no advice")
    evidence: list[CitationOut] = Field(min_length=1, max_length=3)


class RiskAnswer(BaseModel):
    risks: list[RiskItem] = Field(default_factory=list)


class BidNote(BaseModel):
    bid_id: str
    note: str = Field(description="One or two factual sentences about this bid")


class MemoNarrative(BaseModel):
    summary: str = Field(description="A short factual summary of the evaluation, at most 150 words")
    bid_notes: list[BidNote] = Field(default_factory=list)

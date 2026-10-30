"""Domain models (spec §7). All LLM outputs are parsed into these; no free-text parsing."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- enums
class PageSource(StrEnum):
    TEXT_LAYER = "TEXT_LAYER"
    OCR = "OCR"


class PageFlag(StrEnum):
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    SUSPECTED_INJECTION = "SUSPECTED_INJECTION"


class DocumentRole(StrEnum):
    RFP = "RFP"
    BID = "BID"


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_FOUND = "NOT_FOUND"


class VerificationStatus(StrEnum):
    VERIFIED = "VERIFIED"
    FUZZY_VERIFIED = "FUZZY_VERIFIED"
    UNVERIFIED = "UNVERIFIED"


class FindingStatus(StrEnum):
    AUTO_ACCEPTED = "AUTO_ACCEPTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    APPROVED = "APPROVED"
    OVERRIDDEN = "OVERRIDDEN"


class RiskSource(StrEnum):
    RULE = "RULE"
    LLM = "LLM"


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class RiskType(StrEnum):
    PRICE_OUTLIER_LOW = "PRICE_OUTLIER_LOW"
    PRICE_OUTLIER_HIGH = "PRICE_OUTLIER_HIGH"
    MISSING_MANDATORY_DOCUMENT = "MISSING_MANDATORY_DOCUMENT"
    EXPIRED_DOCUMENT = "EXPIRED_DOCUMENT"
    ARITHMETIC_ERROR = "ARITHMETIC_ERROR"
    CONTRADICTION = "CONTRADICTION"
    VAGUE_COMMITMENT = "VAGUE_COMMITMENT"
    SUSPECTED_INJECTION = "SUSPECTED_INJECTION"


# ---------------------------------------------------------------- documents
class Page(_Model):
    number: int = Field(ge=1)
    text: str
    normalised_text: str
    source: PageSource
    ocr_confidence: float | None = Field(default=None, ge=0, le=100)
    flags: list[PageFlag] = Field(default_factory=list)


class Section(_Model):
    id: str
    title: str
    start_page: int = Field(ge=1)
    end_page: int = Field(ge=1)
    text: str = ""

    @model_validator(mode="after")
    def _page_range(self) -> Section:
        if self.end_page < self.start_page:
            raise ValueError("end_page must be >= start_page")
        return self


class Document(_Model):
    id: str = Field(default_factory=lambda: new_id("doc"))
    tender_id: str
    bid_id: str | None = None
    role: DocumentRole
    filename: str
    sha256: str
    pages: list[Page] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)


class Tender(_Model):
    id: str = Field(default_factory=lambda: new_id("tnd"))
    name: str
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------- evidence
class Evidence(_Model):
    quote: str
    page: int = Field(ge=1)
    verification: VerificationStatus = VerificationStatus.UNVERIFIED


# ---------------------------------------------------------------- criteria
class MandatoryItem(_Model):
    id: str
    name: str
    description: str
    source: Evidence


class WeightedCriterion(_Model):
    id: str
    name: str
    description: str
    weight: float = Field(gt=0)
    max_score: int = Field(gt=0)
    scoring_guidance: str
    source: Evidence


class CriteriaSet(_Model):
    tender_id: str
    version: int = Field(default=1, ge=1)
    bid_deadline: date | None = None  # expiry checks are made against this date
    mandatory: list[MandatoryItem]
    weighted: list[WeightedCriterion]

    @model_validator(mode="after")
    def _weights_sum_to_100(self) -> CriteriaSet:
        total = sum(c.weight for c in self.weighted)
        if abs(total - 100.0) > 1e-6:
            raise ValueError(f"criteria weights must sum to 100, got {total}")
        return self


# ---------------------------------------------------------------- findings
class _FindingBase(_Model):
    id: str
    tender_id: str
    bid_id: str
    confidence: float = Field(ge=0, le=1)
    status: FindingStatus = FindingStatus.NEEDS_REVIEW
    review_reasons: list[str] = Field(default_factory=list)


class ComplianceFinding(_FindingBase):
    id: str = Field(default_factory=lambda: new_id("cmp"))
    item_id: str
    verdict: Verdict | None = None  # None = no valid answer was produced (always NEEDS_REVIEW)
    evidence: list[Evidence] = Field(default_factory=list)
    rationale: str = ""


class ScoreFinding(_FindingBase):
    id: str = Field(default_factory=lambda: new_id("scr"))
    criterion_id: str
    score: int | None = Field(default=None, ge=0)  # None = no valid score (NEEDS_REVIEW)
    max_score: int = Field(gt=0)
    evidence: list[Evidence] = Field(default_factory=list, max_length=3)
    strengths: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _score_in_range(self) -> ScoreFinding:
        if self.score is not None and self.score > self.max_score:
            raise ValueError(f"score {self.score} exceeds max_score {self.max_score}")
        return self


class RiskFlag(_Model):
    id: str = Field(default_factory=lambda: new_id("rsk"))
    tender_id: str
    bid_id: str
    type: RiskType
    severity: Severity
    description: str
    evidence: list[Evidence] = Field(default_factory=list)
    source: RiskSource
    status: FindingStatus = FindingStatus.NEEDS_REVIEW
    review_reasons: list[str] = Field(default_factory=list)


class Override(_Model):
    id: str = Field(default_factory=lambda: new_id("ovr"))
    finding_id: str
    officer: str
    old_value: str
    new_value: str
    reason: str = Field(min_length=1)
    timestamp: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _reason_not_blank(self) -> Override:
        if not self.reason.strip():
            raise ValueError("an override requires a non-blank reason")
        return self


# ---------------------------------------------------------------- runs
class RunRecord(_Model):
    run_id: str = Field(default_factory=lambda: new_id("run"))
    tender_id: str
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    config_snapshot: dict[str, object] = Field(default_factory=dict)
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    model_ids: list[str] = Field(default_factory=list)
    timings_s: dict[str, float] = Field(default_factory=dict)
    token_usage: dict[str, int] = Field(default_factory=dict)
    cost_estimate_usd: float = 0.0

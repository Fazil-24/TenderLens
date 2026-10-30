"""Risk reviewer (spec §6.9): rule risks from code, contradiction and vagueness risks from the LLM.

Rule risks (source RULE) are calculated from facts the model only *read*:
missing mandatory items (from the compliance findings), expired documents, arithmetic errors in
the price schedule, and abnormally low or high prices (median of all bids). The model reads the
numbers and dates (`bid_facts`) and the code checks them; the number strings are verified against
the page, so a mis-transcribed figure cannot create a false arithmetic error. The model also
looks for internal contradictions and vague commitments (source LLM), with verified quotes.
Prompt-injection risks are created at intake and are not touched here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date

from tenderlens.config import Settings
from tenderlens.core.aggregate import (
    PriceStats,
    check_price_schedule,
)
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    Document,
    Evidence,
    FindingStatus,
    PageFlag,
    PageSource,
    RiskFlag,
    RiskSource,
    RiskType,
    Severity,
    Verdict,
    VerificationStatus,
)
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.criteria import document_text
from tenderlens.core.steps.schemas import BidFacts, RiskAnswer
from tenderlens.core.verify.award import award_language_errors
from tenderlens.core.verify.citations import Citation, citation_errors, verify_citations
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.runner import LlmResult, LlmRunner

FACTS_STEP = "bid_facts"
RISK_STEP = "risk_review"
_KIND_NAMES = {
    "TRADE_LICENCE": "Trade licence",
    "ICV_CERTIFICATE": "ICV certificate",
    "BID_BOND": "Bid bond",
}


@dataclass
class RiskOutput:
    risks: list[RiskFlag] = field(default_factory=list)
    facts: BidFacts | None = None
    results: list[LlmResult[BidFacts] | LlmResult[RiskAnswer]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # steps that could not be completed


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def _numbers_on_page(text: str) -> set[float]:
    """Every number printed on a page (digits normalised, separators removed)."""
    tokens = re.findall(r"\d[\d,]*(?:\.\d+)?", normalise(text))
    return {round(float(t.replace(",", "")), 2) for t in tokens}


def _number_present(value: float, page_numbers: set[float]) -> bool:
    return round(value, 2) in page_numbers


def _total_follows_quote(total: float, quote: str, page_text: str) -> bool:
    """The stated total is the first number at or after the quoted line (else the last before).

    A figure that merely appears somewhere on the price page (a quantity, a line total) is not
    accepted as the total.
    """
    text, wanted = normalise(page_text), normalise(quote)
    at = text.find(wanted)
    if at < 0:
        return True  # the quote check reports that; nothing to add here
    after = re.findall(r"\d[\d,]*(?:\.\d+)?", text[at:])
    before = re.findall(r"\d[\d,]*(?:\.\d+)?", text[:at])
    token = after[0] if after else (before[-1] if before else "")
    return bool(token) and round(float(token.replace(",", "")), 2) == round(total, 2)


# ----------------------------------------------------------------------------- facts
def facts_errors(facts: BidFacts, doc: Document, settings: Settings) -> list[str]:
    """Check the transcription: numbers must be on the price page, quotes must verify."""
    errors: list[str] = []
    pages = {p.number: p for p in doc.pages}
    if facts.price_lines or facts.stated_total is not None:
        page = pages.get(facts.price_page)
        if page is None:
            errors.append(
                f"price_page {facts.price_page} is not a page of the bid; give the page of the "
                "price schedule"
            )
        else:
            present = _numbers_on_page(page.text)
            for line in facts.price_lines:
                for label, value in (
                    ("quantity", line.quantity), ("unit price", line.unit_price),
                    ("line total", line.line_total),
                ):
                    if not _number_present(value, present):
                        errors.append(
                            f'the {label} {value:g} of "{line.description[:60]}" does not appear '
                            f"on page {facts.price_page}; copy the number exactly as printed"
                        )
            if facts.stated_total is not None:
                if not _number_present(facts.stated_total, present):
                    errors.append(
                        f"the stated total {facts.stated_total:g} does not appear on page "
                        f"{facts.price_page}; copy it exactly as printed"
                    )
                quote_errors = citation_errors(
                    [Citation(facts.total_quote, facts.price_page)], doc.pages,
                    settings.fuzzy_threshold,
                )
                errors.extend(quote_errors)
                if not quote_errors and not _total_follows_quote(
                    facts.stated_total, facts.total_quote, page.text
                ):
                    errors.append(
                        f"the stated total {facts.stated_total:g} is not the number printed next "
                        f'to "{facts.total_quote[:60]}"; give the total that line states'
                    )
    kinds = [d.kind for d in facts.documents]
    if len(kinds) != len(set(kinds)):
        errors.append("each document kind may appear only once")
    for fact in facts.documents:
        if fact.expiry_date.strip() and _parse_date(fact.expiry_date) is None:
            errors.append(
                f'{fact.kind}: "{fact.expiry_date}" is not a date in yyyy-mm-dd form; '
                "leave it empty if the bid shows no date"
            )
        errors.extend(
            f"{fact.kind}: {e}"
            for e in citation_errors(
                [Citation(fact.quote, fact.page)], doc.pages, settings.fuzzy_threshold
            )
        )
    return errors


def extract_facts(
    runner: LlmRunner, doc: Document, settings: Settings, bid_id: str
) -> LlmResult[BidFacts]:
    return runner.run(
        load_prompt("bid_facts"),
        BidFacts,
        step=FACTS_STEP,
        bid_id=bid_id,
        untrusted={"bid_text": document_text(doc)},
        validators=[lambda facts: facts_errors(facts, doc, settings)],
        max_repairs=settings.citation_repair_attempts,
    )


# ----------------------------------------------------------------------------- rule risks
def _evidence(quote: str, page: int, doc: Document, settings: Settings) -> list[Evidence]:
    if not quote.strip() or page < 1:
        return []
    return verify_citations([Citation(quote, page)], doc.pages, settings.fuzzy_threshold)


def _status(evidence: Sequence[Evidence], doc: Document) -> tuple[FindingStatus, list[str]]:
    """A rule risk is accepted when it rests on verified text-layer evidence; else reviewed."""
    pages = {p.number: p for p in doc.pages}
    reasons: list[str] = []
    for item in evidence:
        if item.verification is VerificationStatus.UNVERIFIED:
            reasons.append(f"evidence on page {item.page} is not verified")
        page = pages.get(item.page)
        if page is None:
            continue
        if page.source is PageSource.OCR:
            reasons.append(f"derived from scanned (OCR) text on page {item.page}; check the scan")
        if PageFlag.LOW_CONFIDENCE in page.flags:
            reasons.append(f"page {item.page} is low-confidence OCR")
        if PageFlag.SUSPECTED_INJECTION in page.flags:
            reasons.append(f"suspected prompt injection on page {item.page}")
    reasons = list(dict.fromkeys(reasons))
    return (FindingStatus.NEEDS_REVIEW if reasons else FindingStatus.AUTO_ACCEPTED), reasons


def rule_risks(
    doc: Document,
    criteria: CriteriaSet,
    facts: BidFacts | None,
    compliance: Sequence[ComplianceFinding],
    settings: Settings,
    tender_id: str,
    bid_id: str,
) -> list[RiskFlag]:
    risks: list[RiskFlag] = []
    names = {m.id: m.name for m in criteria.mandatory}

    for finding in compliance:
        if finding.verdict is Verdict.NOT_FOUND:
            risks.append(
                RiskFlag(
                    tender_id=tender_id, bid_id=bid_id, type=RiskType.MISSING_MANDATORY_DOCUMENT,
                    severity=Severity.HIGH,
                    description=f"{finding.item_id} ({names.get(finding.item_id, '')}): "
                    "nothing in the bid satisfies this mandatory requirement",
                    source=RiskSource.RULE,
                    status=(
                        FindingStatus.AUTO_ACCEPTED
                        if finding.status is FindingStatus.AUTO_ACCEPTED
                        else FindingStatus.NEEDS_REVIEW
                    ),
                    review_reasons=list(finding.review_reasons),
                )
            )
    if facts is None:
        return risks

    deadline = criteria.bid_deadline
    if deadline is not None:
        for fact in facts.documents:
            expiry = _parse_date(fact.expiry_date)
            if expiry is None or expiry >= deadline:
                continue
            evidence = _evidence(fact.quote, fact.page, doc, settings)
            status, reasons = _status(evidence, doc)
            risks.append(
                RiskFlag(
                    tender_id=tender_id, bid_id=bid_id, type=RiskType.EXPIRED_DOCUMENT,
                    severity=Severity.HIGH,
                    description=f"{_KIND_NAMES[fact.kind]} expires on {expiry}, before the bid "
                    f"deadline {deadline}",
                    evidence=evidence, source=RiskSource.RULE, status=status,
                    review_reasons=reasons,
                )
            )

    table = [
        (ln.description, ln.quantity, ln.unit_price, ln.line_total) for ln in facts.price_lines
    ]
    for issue in check_price_schedule(table, facts.stated_total):
        if issue.line_index is not None:
            quote = facts.price_lines[issue.line_index].description
        else:
            quote = facts.total_quote
        evidence = _evidence(quote, facts.price_page, doc, settings)
        status, reasons = _status(evidence, doc)
        risks.append(
            RiskFlag(
                tender_id=tender_id, bid_id=bid_id, type=RiskType.ARITHMETIC_ERROR,
                severity=Severity.MEDIUM, description=f"Price schedule: {issue.description}",
                evidence=evidence, source=RiskSource.RULE, status=status, review_reasons=reasons,
            )
        )
    return risks


def price_outlier_risks(
    stats: PriceStats,
    facts_by_bid: dict[str, BidFacts],
    docs: dict[str, Document],
    settings: Settings,
    tender_id: str,
) -> list[RiskFlag]:
    risks: list[RiskFlag] = []
    for outlier in stats.outliers:
        facts = facts_by_bid[outlier.bid_id]
        doc = docs[outlier.bid_id]
        evidence = _evidence(facts.total_quote, facts.price_page, doc, settings)
        status, reasons = _status(evidence, doc)
        direction = "below" if outlier.deviation_pct < 0 else "above"
        risks.append(
            RiskFlag(
                tender_id=tender_id, bid_id=outlier.bid_id, type=outlier.type,
                severity=(
                    Severity.HIGH if abs(outlier.deviation_pct) > 1.5 * settings.price_deviation_pct
                    else Severity.MEDIUM
                ),
                description=(
                    f"Total price {outlier.price:,.0f} is {abs(outlier.deviation_pct):.0f}% "
                    f"{direction} the median {outlier.median:,.0f} of {len(stats.prices)} bids"
                ),
                evidence=evidence, source=RiskSource.RULE, status=status, review_reasons=reasons,
            )
        )
    return risks


# ----------------------------------------------------------------------------- LLM risks
def _risk_validator(doc: Document, settings: Settings) -> Callable[[RiskAnswer], list[str]]:
    def check(answer: RiskAnswer) -> list[str]:
        errors: list[str] = []
        for i, risk in enumerate(answer.risks, start=1):
            label = f"risk {i} ({risk.type})"
            cited = [Citation(e.quote, e.page) for e in risk.evidence]
            problems = citation_errors(cited, doc.pages, settings.fuzzy_threshold)
            errors.extend(f"{label}: {e}" for e in problems)
            errors.extend(award_language_errors(risk.description, f"{label} description"))
            if risk.type == "CONTRADICTION":
                distinct = {normalise(e.quote) for e in risk.evidence}
                if len(distinct) < 2:
                    errors.append(f"{label}: a contradiction needs quotes from two places")
        return errors

    return check


def llm_risks(
    runner: LlmRunner, doc: Document, settings: Settings, tender_id: str, bid_id: str
) -> tuple[list[RiskFlag], LlmResult[RiskAnswer]]:
    result = runner.run(
        load_prompt("risk_review"),
        RiskAnswer,
        step=RISK_STEP,
        bid_id=bid_id,
        untrusted={"bid_text": document_text(doc)},
        validators=[_risk_validator(doc, settings)],
        max_repairs=settings.citation_repair_attempts,
    )
    risks: list[RiskFlag] = []
    if result.ok and result.value is not None:
        for item in result.value.risks:
            evidence = verify_citations(
                [Citation(e.quote, e.page) for e in item.evidence], doc.pages,
                settings.fuzzy_threshold,
            )
            _, reasons = _status(evidence, doc)
            risks.append(
                RiskFlag(
                    tender_id=tender_id, bid_id=bid_id,
                    type=RiskType(item.type), severity=Severity(item.severity),
                    description=item.description, evidence=evidence, source=RiskSource.LLM,
                    status=FindingStatus.NEEDS_REVIEW,  # a judgment: the officer confirms it
                    review_reasons=["identified by the model; confirm it", *reasons],
                )
            )
    return risks, result


def review_bid(
    runner: LlmRunner,
    doc: Document,
    criteria: CriteriaSet,
    compliance: Sequence[ComplianceFinding],
    settings: Settings,
    tender_id: str,
    bid_id: str,
) -> RiskOutput:
    """Facts, rule risks and model risks for one bid. A step that fails is recorded, not raised."""
    out = RiskOutput()
    facts_result = extract_facts(runner, doc, settings, bid_id)
    out.results.append(facts_result)
    if facts_result.ok and facts_result.value is not None:
        out.facts = facts_result.value
    else:
        out.errors.append("price and date extraction: " + "; ".join(facts_result.errors)[:300])
    out.risks.extend(rule_risks(doc, criteria, out.facts, compliance, settings, tender_id, bid_id))
    risks, risk_result = llm_risks(runner, doc, settings, tender_id, bid_id)
    out.results.append(risk_result)
    if risk_result.ok:
        out.risks.extend(risks)
    else:
        reason = "; ".join(risk_result.errors)[:300]
        out.errors.append(f"contradiction and vagueness review: {reason}")
    return out

"""Confidence routing (spec §6.11): which findings need a human before they count.

A finding is NEEDS_REVIEW if any of these hold: the model's confidence is below the threshold, a
citation is not verified, a cited page is low-confidence OCR, a cited page is suspected of
prompt injection, or the model could not produce a valid answer. Additions beyond the spec,
found on the Arabic scan of the demo set and by the evaluation harness on all 40 bids:
- A NOT_FOUND verdict cites nothing, so if the bid has unreadable (low-confidence) pages the item
  may simply be on one of them: reviewed. The same holds for any scanned bid: OCR can drop or
  garble a line without lowering the page's mean confidence, and a missing item is a serious
  claim, so NOT_FOUND on a bid with any OCR page is reviewed (the eval found five such verdicts
  wrong and auto-accepted).
- A FAIL that cites scanned (OCR) text is reviewed. A FAIL can disqualify a bid, OCR drops values
  (a model once read an empty expiry date as "expired" with full confidence), and a quote from
  garbled text still "verifies" because the garble really is on the page.
Otherwise the finding is AUTO_ACCEPTED, which still shows the officer the evidence and can be
overridden.
"""

from __future__ import annotations

from collections.abc import Sequence

from tenderlens.config import Settings
from tenderlens.core.models import (
    Evidence,
    FindingStatus,
    Page,
    PageFlag,
    PageSource,
    Verdict,
    VerificationStatus,
)


def route(
    *,
    confidence: float,
    evidence: Sequence[Evidence],
    pages: Sequence[Page],
    settings: Settings,
    answer_errors: Sequence[str] = (),
    verdict: Verdict | None = None,
    needs_evidence: bool = False,
) -> tuple[FindingStatus, list[str]]:
    """Status and the reasons (empty when auto-accepted)."""
    by_number = {p.number: p for p in pages}
    reasons: list[str] = []

    if answer_errors:
        shown = "; ".join(answer_errors)[:400]
        reasons.append(f"no valid answer from the model after repair attempts: {shown}")
    if confidence < settings.confidence_threshold:
        reasons.append(
            f"model confidence {confidence:.2f} is below the threshold "
            f"{settings.confidence_threshold:.2f}"
        )
    if needs_evidence and not evidence:
        reasons.append("no evidence was cited")
    ocr_pages: list[int] = []
    for item in evidence:
        if item.verification is VerificationStatus.UNVERIFIED:
            reasons.append(f'citation not verified on page {item.page}: "{item.quote[:80]}"')
        page = by_number.get(item.page)
        if page is None:
            continue
        if page.source is PageSource.OCR:
            ocr_pages.append(item.page)
        if PageFlag.LOW_CONFIDENCE in page.flags:
            reasons.append(f"cited page {item.page} is low-confidence OCR")
        if PageFlag.SUSPECTED_INJECTION in page.flags:
            reasons.append(f"suspected prompt injection on cited page {item.page}")
    if verdict is Verdict.FAIL and ocr_pages:
        reasons.append(
            f"a FAIL rests on scanned (OCR) text on page(s) {sorted(set(ocr_pages))}; "
            "confirm it against the scan"
        )
    if verdict is Verdict.NOT_FOUND:
        unreadable = [p.number for p in pages if PageFlag.LOW_CONFIDENCE in p.flags]
        scanned = [p.number for p in pages if p.source is PageSource.OCR]
        if unreadable:
            reasons.append(
                f"not found, but pages {unreadable} could not be read reliably "
                "and may contain it"
            )
        elif scanned:
            reasons.append(
                "not found, but this bid is a scan read by OCR, which can miss text; "
                "check the scan"
            )
    reasons = list(dict.fromkeys(reasons))  # keep order, drop repeats
    return (FindingStatus.NEEDS_REVIEW if reasons else FindingStatus.AUTO_ACCEPTED), reasons

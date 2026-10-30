"""Citation verifier (spec §6.7): does the quote really exist on the cited page?

Quote and page text are normalised the same way (Arabic spelling variants, digits, spacing).
An exact substring match is VERIFIED; a fuzzy partial match above the configured threshold,
which tolerates OCR noise, is FUZZY_VERIFIED; anything else is UNVERIFIED and is never shown as
fact. A quote may elide text with "..."; every fragment must then be found on the page.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from rapidfuzz import fuzz

from tenderlens.core.models import Evidence, Page, VerificationStatus
from tenderlens.core.normalise import normalise

_ELLIPSIS = re.compile(r"\.{3,}|…")
_MIN_FUZZY_CHARS = 12  # a shorter fragment matches almost anything approximately


@dataclass(frozen=True)
class Citation:
    """A quote and page as the model returned them (not yet verified)."""

    quote: str
    page: int


def _fragments(quote: str) -> list[str]:
    parts = [normalise(p) for p in _ELLIPSIS.split(quote)]
    return [p for p in parts if p]


def verify_quote(quote: str, page_text_normalised: str, threshold: float) -> VerificationStatus:
    fragments = _fragments(quote)
    if not fragments:
        return VerificationStatus.UNVERIFIED
    if all(f in page_text_normalised for f in fragments):
        return VerificationStatus.VERIFIED
    for fragment in fragments:
        if fragment in page_text_normalised:
            continue
        if len(fragment) < _MIN_FUZZY_CHARS:
            return VerificationStatus.UNVERIFIED
        if fuzz.partial_ratio(fragment, page_text_normalised) < threshold:
            return VerificationStatus.UNVERIFIED
    return VerificationStatus.FUZZY_VERIFIED


def verify_citations(
    citations: Sequence[Citation], pages: Sequence[Page], threshold: float
) -> list[Evidence]:
    """Evidence for each citation, with its verification status."""
    by_number = {p.number: p.normalised_text for p in pages}
    out = []
    for c in citations:
        text = by_number.get(c.page)
        status = (
            verify_quote(c.quote, text, threshold)
            if text is not None
            else VerificationStatus.UNVERIFIED
        )
        out.append(Evidence(quote=c.quote, page=max(c.page, 1), verification=status))
    return out


def find_pages(quote: str, pages: Sequence[Page], threshold: float) -> list[int]:
    """Pages on which the quote verifies (used to tell the model where it actually is)."""
    return [
        p.number
        for p in pages
        if verify_quote(quote, p.normalised_text, threshold) is not VerificationStatus.UNVERIFIED
    ]


def citation_errors(
    citations: Sequence[Citation], pages: Sequence[Page], threshold: float
) -> list[str]:
    """Repair messages for citations that do not verify (empty = all fine)."""
    numbers = {p.number for p in pages}
    errors = []
    for evidence, citation in zip(
        verify_citations(citations, pages, threshold), citations, strict=True
    ):
        if evidence.verification is not VerificationStatus.UNVERIFIED:
            continue
        if citation.page not in numbers:
            errors.append(
                f'page {citation.page} does not exist in the text you were given '
                f"(pages: {sorted(numbers)}); cite a page number that appears in the text"
            )
            continue
        elsewhere = find_pages(citation.quote, pages, threshold)
        hint = f"; that text appears on page {elsewhere[0]}" if elsewhere else ""
        errors.append(
            f'your quote "{citation.quote[:120]}" was not found on page {citation.page}{hint}. '
            "Quote exactly from the page, or return NOT_FOUND if the information is not there"
        )
    return errors


def summarise(evidence: Sequence[Evidence]) -> dict[str, int]:
    counts = {s.value: 0 for s in VerificationStatus}
    for e in evidence:
        counts[e.verification.value] += 1
    return counts

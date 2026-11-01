"""Confidence routing: when a finding needs a human (spec §6.11)."""

from __future__ import annotations

from typing import Any

import pytest

from tenderlens.config import Settings
from tenderlens.core.models import (
    Document,
    Evidence,
    FindingStatus,
    PageFlag,
    PageSource,
    Verdict,
    VerificationStatus,
)
from tenderlens.core.routing import route
from tenderlens.core.steps.intake import IntakeStats

Extractions = dict[str, tuple[Document, IntakeStats]]
SETTINGS = Settings()
OK, FUZZY, BAD = (
    VerificationStatus.VERIFIED,
    VerificationStatus.FUZZY_VERIFIED,
    VerificationStatus.UNVERIFIED,
)


@pytest.fixture(scope="module")
def pages(digital_extractions: Extractions) -> list[Any]:
    return digital_extractions["bid_01"][0].pages


def _ev(page: int, status: VerificationStatus = OK) -> Evidence:
    return Evidence(quote="a quote taken from the page", page=page, verification=status)


def _route(pages: list[Any], **kw: Any) -> tuple[FindingStatus, list[str]]:
    values: dict[str, Any] = {"confidence": 0.95, "evidence": [_ev(4)], "pages": pages,
                              "settings": SETTINGS}
    values.update(kw)
    return route(**values)


def _flag(pages: list[Any], number: int, flag: PageFlag) -> list[Any]:
    return [p.model_copy(update={"flags": [flag]}) if p.number == number else p for p in pages]


def test_a_confident_fully_verified_finding_is_auto_accepted(pages: list[Any]) -> None:
    assert _route(pages) == (FindingStatus.AUTO_ACCEPTED, [])


def test_fuzzy_verified_evidence_is_accepted_but_unverified_is_not(pages: list[Any]) -> None:
    assert _route(pages, evidence=[_ev(4, FUZZY)])[0] is FindingStatus.AUTO_ACCEPTED
    status, reasons = _route(pages, evidence=[_ev(4), _ev(5, BAD)])
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ['citation not verified on page 5: "a quote taken from the page"']


def test_low_confidence_is_reviewed_and_the_threshold_comes_from_config(pages: list[Any]) -> None:
    status, reasons = _route(pages, confidence=SETTINGS.confidence_threshold - 0.01)
    assert status is FindingStatus.NEEDS_REVIEW and "below the threshold" in reasons[0]
    assert _route(pages, confidence=SETTINGS.confidence_threshold)[0] is FindingStatus.AUTO_ACCEPTED
    strict = Settings(confidence_threshold=0.99)
    assert _route(pages, confidence=0.95, settings=strict)[0] is FindingStatus.NEEDS_REVIEW


def test_a_citation_on_a_low_confidence_ocr_page_is_reviewed(pages: list[Any]) -> None:
    flagged = _flag(pages, 4, PageFlag.LOW_CONFIDENCE)
    status, reasons = _route(flagged)
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ["cited page 4 is low-confidence OCR"]
    assert _route(flagged, evidence=[_ev(5)])[0] is FindingStatus.AUTO_ACCEPTED  # other page


def test_a_citation_on_a_page_with_suspected_injection_is_reviewed(pages: list[Any]) -> None:
    flagged = _flag(pages, 4, PageFlag.SUSPECTED_INJECTION)
    status, reasons = _route(flagged)
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ["suspected prompt injection on cited page 4"]


def test_a_fail_that_rests_on_ocr_text_is_reviewed_but_a_pass_is_not(pages: list[Any]) -> None:
    """Found live: a model read an unreadable expiry date on a scan as 'expired', confidence 1.0."""
    scanned = [
        p.model_copy(update={"source": PageSource.OCR, "ocr_confidence": 85.0}) if p.number == 4 else p
        for p in pages
    ]
    status, reasons = _route(scanned, verdict=Verdict.FAIL)
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ["a FAIL rests on scanned (OCR) text on page(s) [4]; confirm it against the scan"]
    assert _route(scanned, verdict=Verdict.PASS)[0] is FindingStatus.AUTO_ACCEPTED
    assert _route(pages, verdict=Verdict.FAIL)[0] is FindingStatus.AUTO_ACCEPTED  # text layer: exact


def test_an_exhausted_repair_loop_is_reviewed_with_the_errors(pages: list[Any]) -> None:
    status, reasons = _route(pages, answer_errors=["attempt 1: bad quote", "attempt 2: bad quote"])
    assert status is FindingStatus.NEEDS_REVIEW
    assert "no valid answer from the model" in reasons[0] and "bad quote" in reasons[0]


def test_pass_and_fail_need_evidence_but_not_found_does_not(pages: list[Any]) -> None:
    status, reasons = _route(pages, evidence=[], needs_evidence=True, verdict=Verdict.PASS)
    assert status is FindingStatus.NEEDS_REVIEW and reasons == ["no evidence was cited"]
    assert _route(pages, evidence=[], verdict=Verdict.NOT_FOUND)[0] is FindingStatus.AUTO_ACCEPTED


def test_not_found_is_reviewed_when_the_bid_has_unreadable_pages(pages: list[Any]) -> None:
    unreadable = _flag(_flag(pages, 7, PageFlag.LOW_CONFIDENCE), 9, PageFlag.LOW_CONFIDENCE)
    status, reasons = _route(unreadable, evidence=[], verdict=Verdict.NOT_FOUND)
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ["not found, but pages [7, 9] could not be read reliably and may contain it"]
    # a PASS that cites a readable page is unaffected by unreadable pages elsewhere
    assert _route(unreadable, verdict=Verdict.PASS)[0] is FindingStatus.AUTO_ACCEPTED


def test_not_found_is_reviewed_when_any_page_of_the_bid_was_read_by_ocr(pages: list[Any]) -> None:
    """Found by the eval: OCR can drop a line without lowering a page's mean confidence."""
    scanned = [
        p.model_copy(update={"source": PageSource.OCR, "ocr_confidence": 92.0}) if p.number == 6 else p
        for p in pages
    ]
    status, reasons = _route(scanned, evidence=[], verdict=Verdict.NOT_FOUND)
    assert status is FindingStatus.NEEDS_REVIEW
    assert reasons == ["not found, but this bid is a scan read by OCR, which can miss text; check the scan"]
    assert _route(scanned, verdict=Verdict.PASS)[0] is FindingStatus.AUTO_ACCEPTED


def test_several_reasons_are_all_reported_without_repeats(pages: list[Any]) -> None:
    flagged = _flag(pages, 4, PageFlag.LOW_CONFIDENCE)
    status, reasons = _route(
        flagged, confidence=0.2, evidence=[_ev(4, BAD), _ev(4, BAD)], answer_errors=["x"]
    )
    assert status is FindingStatus.NEEDS_REVIEW
    assert len(reasons) == len(set(reasons)) == 4  # errors, confidence, citation, low-confidence

"""Citation verifier on real pages of the synthetic bids (English, Arabic, text layer)."""

from __future__ import annotations

from typing import Any

import pytest

from tenderlens.config import Settings
from tenderlens.core.models import Document, VerificationStatus
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.intake import IntakeStats
from tenderlens.core.verify.citations import (
    Citation,
    citation_errors,
    find_pages,
    summarise,
    verify_citations,
    verify_quote,
)

Extractions = dict[str, tuple[Document, IntakeStats]]
THRESHOLD = Settings().fuzzy_threshold
V, F, U = (
    VerificationStatus.VERIFIED,
    VerificationStatus.FUZZY_VERIFIED,
    VerificationStatus.UNVERIFIED,
)


def _licence_page(docs: Extractions, bid_id: str, truth: dict[str, Any]) -> tuple[Document, int]:
    doc = docs[bid_id][0]
    return doc, truth["bids"][bid_id]["mandatory"]["M1"]["evidence_page"]


def _long_line(doc: Document, page_no: int) -> str:
    lines = [ln for ln in doc.pages[page_no - 1].text.splitlines() if len(ln) > 25]
    return max(lines, key=len)


def test_an_exact_quote_is_verified(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    quote = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"]
    assert verify_quote(quote, doc.pages[page - 1].normalised_text, THRESHOLD) is V


def test_arabic_quotes_survive_spelling_and_digit_variants(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_04", truth)
    text = doc.pages[page - 1]
    line = _long_line(doc, page)
    decorated = "".join(ch + ("َ" if ch == "ل" else "") for ch in line)  # add fatha marks
    variant = decorated.replace("ة", "ه").replace("أ", "ا")
    assert verify_quote(variant, text.normalised_text, THRESHOLD) is V
    western = line.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
    assert verify_quote(western, text.normalised_text, THRESHOLD) is V


def test_ocr_like_damage_gives_fuzzy_verified_and_a_different_text_is_unverified(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    page_text = doc.pages[page - 1].normalised_text
    line = _long_line(doc, page)
    damaged = line[:10] + line[11:20] + "X" + line[21:]  # drop one character, change another
    assert verify_quote(damaged, page_text, THRESHOLD) is F
    other_page = doc.pages[page + 3].normalised_text  # a different section of the same bid
    assert verify_quote(line, other_page, THRESHOLD) is U
    assert verify_quote("", page_text, THRESHOLD) is U
    assert verify_quote("   ", page_text, THRESHOLD) is U


def test_a_short_wrong_fragment_is_not_rescued_by_fuzzy_matching(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    number = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"]
    wrong = number[:-1] + ("0" if number[-1] != "0" else "1")
    assert verify_quote(wrong, doc.pages[page - 1].normalised_text, THRESHOLD) is U


def test_elided_quotes_need_every_fragment_on_the_page(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    lines = [ln for ln in doc.pages[page - 1].text.splitlines() if len(ln) > 8]
    text = doc.pages[page - 1].normalised_text
    assert verify_quote(f"{lines[1]} ... {lines[-1]}", text, THRESHOLD) is V
    assert verify_quote(f"{lines[1]}…{lines[-1]}", text, THRESHOLD) is V
    foreign = truth["bids"]["bid_02"]["mandatory"]["M1"]["evidence_text"]  # another bidder's number
    assert verify_quote(f"{lines[1]} ... {foreign}", text, THRESHOLD) is U


def test_citations_on_a_missing_or_wrong_page_are_unverified_and_explained(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    quote = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"]
    ok = Citation(quote, page)
    wrong_page = Citation(quote, page + 1)
    no_such_page = Citation(quote, 99)
    evidence = verify_citations([ok, wrong_page, no_such_page], doc.pages, THRESHOLD)
    assert [e.verification for e in evidence] == [V, U, U]
    assert find_pages(quote, doc.pages, THRESHOLD)[0] == page

    assert citation_errors([ok], doc.pages, THRESHOLD) == []
    (hint,) = citation_errors([wrong_page], doc.pages, THRESHOLD)
    assert f"not found on page {page + 1}" in hint and f"appears on page {page}" in hint
    assert "NOT_FOUND" in hint  # tells the model what it may do instead
    (missing,) = citation_errors([no_such_page], doc.pages, THRESHOLD)
    assert "page 99 does not exist" in missing


def test_every_planted_quote_in_every_digital_bid_verifies_on_its_page(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    """The ground-truth evidence strings must verify (English and Arabic, all 30 digital bids)."""
    checked = 0
    for bid_id, (doc, _) in digital_extractions.items():
        for item in truth["bids"][bid_id]["mandatory"].values():
            if item["evidence_page"] is None:
                continue
            (ev,) = verify_citations(
                [Citation(item["evidence_text"], item["evidence_page"])], doc.pages, THRESHOLD
            )
            assert ev.verification is not U, (bid_id, item["evidence_text"])
            checked += 1
    assert checked > 100


def test_tokens_in_quotes_match_tokens_in_the_text(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    """The model sees tokenised pages, so its quotes contain tokens like <PERSON_1>."""
    doc = digital_extractions["bid_01"][0]
    name = next(i["value"] for i in truth["bids"]["bid_01"]["pii"] if i["type"] == "PERSON")
    text = doc.pages[0].text.replace(name, "<PERSON_1>")
    page = doc.pages[0].model_copy(update={"text": text, "normalised_text": normalise(text)})
    line = next(ln for ln in text.splitlines() if "<PERSON_1>" in ln)
    (ev,) = verify_citations([Citation(line, 1)], [page], THRESHOLD)
    assert ev.verification is V


def test_summary_counts_each_status(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc, page = _licence_page(digital_extractions, "bid_01", truth)
    quote = truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"]
    evidence = verify_citations(
        [Citation(quote, page), Citation(quote, page + 1)], doc.pages, THRESHOLD
    )
    assert summarise(evidence) == {"VERIFIED": 1, "FUZZY_VERIFIED": 0, "UNVERIFIED": 1}


@pytest.mark.parametrize("bid_id", ["bid_01", "bid_04"])
def test_verification_does_not_depend_on_the_page_boundary_whitespace(
    digital_extractions: Extractions, truth: dict[str, Any], bid_id: str
) -> None:
    doc, page = _licence_page(digital_extractions, bid_id, truth)
    lines = [ln for ln in doc.pages[page - 1].text.splitlines() if len(ln) > 8]
    across_lines = " ".join(lines[1:3])  # a quote that spans a line break
    assert verify_quote(across_lines, doc.pages[page - 1].normalised_text, THRESHOLD) is V

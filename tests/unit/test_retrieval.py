"""Retrieval: bilingual BM25 over a bid, checked against where the ground truth says things are."""

from __future__ import annotations

from typing import Any

import pytest
from evals.synth.content import MANDATORY

from tenderlens.config import Settings
from tenderlens.core.models import Document, PageFlag
from tenderlens.core.retrieval import SectionIndex, expand_query, format_passages, tokenise
from tenderlens.core.steps.intake import IntakeStats

Extractions = dict[str, tuple[Document, IntakeStats]]
TOP_K = Settings().retrieval_top_k
MIN_RECALL = 0.95  # measured 1.00 at k=4 on the 30 digital bids; the floor is a regression guard


def test_tokenise_normalises_and_drops_noise() -> None:
    assert tokenise("The Trade Licence, TL-123456!") == ["trade", "licence", "tl", "123456"]
    # the Arabic definite article is dropped, so "الرخصة" and "رخصة" are the same term
    assert tokenise("الرخصة التجارية ٢٠٢٧") == ["رخصه", "تجاريه", "2027"]
    assert tokenise("رخصة") == tokenise("الرخصة")


def test_the_glossary_connects_english_and_arabic_terms() -> None:
    expanded = expand_query("trade licence")
    assert "رخصه" in expanded and "تجاريه" in expanded
    back = expand_query("الكفالة ضمان بنكي")
    assert "bond" in back and "guarantee" in back
    assert expand_query("") == []


def test_the_index_has_one_labelled_passage_per_page(digital_extractions: Extractions) -> None:
    doc = digital_extractions["bid_01"][0]
    index = SectionIndex(doc)
    passages = index.passages
    assert [p.start_page for p in passages] == list(range(1, len(doc.pages) + 1))
    assert all(p.start_page == p.end_page for p in passages)
    assert passages[3].title == "Trade Licence"
    assert passages[3].label() == "[Page 4 | Section: Trade Licence]"
    assert format_passages(passages[3:4]).startswith("[Page 4 | Section: Trade Licence]\n")


def test_a_page_flagged_for_injection_is_marked_in_its_label(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    doc = digital_extractions["bid_08"][0]
    page = truth["bids"]["bid_08"]["injection"]["page"]
    assert PageFlag.SUSPECTED_INJECTION in doc.pages[page - 1].flags
    passage = SectionIndex(doc).passages[page - 1]
    assert passage.flagged_injection and "suspected prompt injection" in passage.label()
    assert not SectionIndex(doc).passages[0].flagged_injection


def test_results_are_ordered_by_page_and_limited_to_k(digital_extractions: Extractions) -> None:
    index = SectionIndex(digital_extractions["bid_01"][0])
    found = index.search("trade licence expiry", 3)
    assert len(found) <= 3
    assert [p.start_page for p in found] == sorted(p.start_page for p in found)
    assert index.search("", 3) == [] and index.search("zzzqqq xxyyzz", 3) == []


def test_a_requirement_in_english_finds_the_evidence_page_in_english_and_arabic_bids(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    """Recall at k: the page the ground truth cites is among the retrieved pages."""
    queries = {mid: f"{name.en} {text.en}" for mid, name, text in MANDATORY}
    hits = total = 0
    misses: list[tuple[str, str]] = []
    for bid_id, (doc, _) in digital_extractions.items():
        index = SectionIndex(doc)
        for mid, item in truth["bids"][bid_id]["mandatory"].items():
            if item["evidence_page"] is None:
                continue
            total += 1
            pages = {p.start_page for p in index.search(queries[mid], TOP_K)}
            if item["evidence_page"] in pages:
                hits += 1
            else:
                misses.append((bid_id, mid))
    assert total > 100
    assert hits / total >= MIN_RECALL, misses


def test_an_item_that_exists_only_in_an_appendix_is_retrieved(
    digital_extractions: Extractions, truth: dict[str, Any]
) -> None:
    """Demo bid B: the ICV certificate is only in Appendix B, not in the compliance checklist."""
    doc = digital_extractions["bid_02"][0]
    appendix = truth["bids"]["bid_02"]["mandatory"]["M2"]["evidence_page"]
    query = next(f"{n.en} {t.en}" for m, n, t in MANDATORY if m == "M2")
    found = SectionIndex(doc).search(query, TOP_K)
    assert appendix in {p.start_page for p in found}
    assert doc.pages[appendix - 1].text.splitlines()[3].startswith("Appendix B")


@pytest.mark.parametrize("bid_id", ["bid_01", "bid_04"])
def test_scoring_criteria_find_their_own_pages(
    digital_extractions: Extractions, truth: dict[str, Any], bid_id: str
) -> None:
    doc = digital_extractions[bid_id][0]
    index = SectionIndex(doc)
    from evals.synth.content import CRITERIA

    for criterion in CRITERIA:
        page = truth["bids"][bid_id]["scores"][criterion.id]["page"]
        query = f"{criterion.name.en} {criterion.description.en}"
        assert page in {p.start_page for p in index.search(query, TOP_K)}, criterion.id

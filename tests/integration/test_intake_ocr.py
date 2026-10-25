"""Real Tesseract (ara+eng) on the synthetic scans. Needs Tesseract and the Arabic data."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tenderlens.config import Settings
from tenderlens.core.models import Document, DocumentRole, PageFlag, PageSource
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.intake import extract_document

# Floors set from measured runs (see docs/DECISIONS.md), with a margin; they are quality
# regressions guards, not targets.
ARABIC_SCAN_MIN_RECALL = 0.70
ENGLISH_SCAN_MIN_RECALL = 0.95


def _ingest(root: Path, truth: dict[str, Any], bid_id: str) -> tuple[Document, Any]:
    bid = truth["bids"][bid_id]
    return extract_document(
        (root / bid["file"]).read_bytes(), f"{bid_id}.pdf", DocumentRole.BID, "tnd_x", bid_id,
        Settings(),
    )


def _recall(doc: Document, root: Path, bid_id: str) -> float:
    data = json.loads((root / "reference_text" / f"{bid_id}.json").read_text(encoding="utf-8"))
    hit = total = 0
    for page, ref in zip(doc.pages, data["pages"], strict=True):
        have = set(re.findall(r"\w+", normalise(page.text)))
        words = re.findall(r"\w+", normalise(ref))
        hit += sum(w in have for w in words)
        total += len(words)
    return hit / total


def test_arabic_scan_bid_c_has_page_numbers_and_confidence(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    """Phase 2 'done when': the Arabic scan (demo bid C) is extracted with pages and confidence."""
    bid_c = truth["demo_set"]["C"]
    assert truth["bids"][bid_c]["scanned"] and truth["bids"][bid_c]["language"] == "ar"
    doc, stats = _ingest(synthetic_full, truth, bid_c)

    assert [p.number for p in doc.pages] == list(range(1, truth["bids"][bid_c]["page_count"] + 1))
    assert all(p.source is PageSource.OCR for p in doc.pages)
    assert stats.ocr_pages == len(doc.pages) and stats.text_layer_pages == 0
    for page in doc.pages:
        assert page.ocr_confidence is not None and 0 <= page.ocr_confidence <= 100
        low = page.ocr_confidence < Settings().ocr_low_confidence
        assert (PageFlag.LOW_CONFIDENCE in page.flags) == low
        assert page.normalised_text == normalise(page.text)
    assert stats.mean_ocr_confidence is not None and stats.mean_ocr_confidence > 70
    assert stats.low_confidence_pages == sum(PageFlag.LOW_CONFIDENCE in p.flags for p in doc.pages)
    assert _recall(doc, synthetic_full, bid_c) >= ARABIC_SCAN_MIN_RECALL
    assert doc.sections and all(1 <= s.start_page <= s.end_page <= 15 for s in doc.sections)

    # The licence number is Latin text inside an Arabic scan: it must be found on its page.
    m1 = truth["bids"][bid_c]["mandatory"]["M1"]
    assert normalise(m1["evidence_text"]) in doc.pages[m1["evidence_page"] - 1].normalised_text


def test_english_scan_is_read_accurately(synthetic_full: Path, truth: dict[str, Any]) -> None:
    doc, stats = _ingest(synthetic_full, truth, "bid_06")
    assert stats.ocr_pages == len(doc.pages)
    assert _recall(doc, synthetic_full, "bid_06") >= ENGLISH_SCAN_MIN_RECALL
    assert stats.low_confidence_pages == 0

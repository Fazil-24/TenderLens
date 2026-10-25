"""Intake on the synthetic dataset: text layer, Arabic repair, sections, OCR routing, errors."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pymupdf
import pytest
from numpy.typing import NDArray

from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import Document, DocumentRole, PageFlag, PageSource
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.intake import extract_document, validate_pdf
from tenderlens.ocr.base import OCRLine, OCRResult


def _extract(root: Path, truth: dict[str, Any], bid_id: str, **kw: Any) -> Document:
    bid = truth["bids"][bid_id]
    settings = kw.pop("settings", Settings(ocr_workers=1))
    doc, _ = extract_document(
        (root / bid["file"]).read_bytes(), f"{bid_id}.pdf", DocumentRole.BID, "tnd_x", bid_id,
        settings, **kw,
    )
    return doc


def _reference(root: Path, name: str) -> list[str]:
    data = json.loads((root / "reference_text" / f"{name}.json").read_text(encoding="utf-8"))
    pages: list[str] = data["pages"]
    return pages


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", normalise(text))


def _recall(doc: Document, reference: list[str]) -> float:
    hit = total = 0
    for page, ref in zip(doc.pages, reference, strict=True):
        have = set(_words(page.text))
        words = _words(ref)
        hit += sum(w in have for w in words)
        total += len(words)
    return hit / total


# ------------------------------------------------------------------ validation
def test_rejects_a_file_that_is_not_a_pdf(synthetic_demo: Path) -> None:
    not_a_pdf = (synthetic_demo / "ground_truth.json").read_bytes()
    with pytest.raises(DataError, match="not a PDF"):
        validate_pdf(not_a_pdf, "ground_truth.json", Settings())


def test_rejects_a_truncated_pdf(synthetic_demo: Path) -> None:
    data = (synthetic_demo / "bids" / "bid_01.pdf").read_bytes()
    with pytest.raises(DataError):
        validate_pdf(data[:200], "cut.pdf", Settings())


def test_rejects_an_encrypted_pdf(synthetic_demo: Path) -> None:
    doc = pymupdf.open(synthetic_demo / "rfp.pdf")  # type: ignore[no-untyped-call]
    encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
    with pytest.raises(DataError, match="encrypted"):
        validate_pdf(encrypted, "locked.pdf", Settings())


def test_rejects_too_many_pages_and_too_large_files(synthetic_demo: Path) -> None:
    data = (synthetic_demo / "rfp.pdf").read_bytes()
    with pytest.raises(DataError, match="exceeds the limit"):
        validate_pdf(data, "rfp.pdf", Settings(max_pages=3))
    with pytest.raises(DataError, match="larger than"):
        validate_pdf(data + b"0" * (2 * 1024 * 1024), "rfp.pdf", Settings(max_file_mb=1))


# ------------------------------------------------------------------ text layer
def test_english_digital_bid_uses_the_text_layer_only(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    doc = _extract(synthetic_full, truth, "bid_01")
    page_count = truth["bids"]["bid_01"]["page_count"]
    assert [p.number for p in doc.pages] == list(range(1, page_count + 1))
    assert all(p.source is PageSource.TEXT_LAYER and p.ocr_confidence is None for p in doc.pages)
    assert not any(p.flags for p in doc.pages)
    assert _recall(doc, _reference(synthetic_full, "bid_01")) == 1.0
    assert doc.pages[0].normalised_text == normalise(doc.pages[0].text)


def test_every_digital_bid_keeps_its_evidence_and_pii_on_the_right_page(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    """Arabic (visual-order, shaped) and English text layers must yield matchable quotes."""
    checked = 0
    for bid_id, bid in truth["bids"].items():
        if bid["scanned"]:
            continue
        doc = _extract(synthetic_full, truth, bid_id)
        recall = _recall(doc, _reference(synthetic_full, bid_id))
        assert recall >= 0.99, (bid_id, recall)
        for mid, m in bid["mandatory"].items():
            if m["evidence_page"] is not None:
                page = doc.pages[m["evidence_page"] - 1]
                assert normalise(m["evidence_text"]) in page.normalised_text, (bid_id, mid)
                checked += 1
        for item in bid["pii"]:
            page = doc.pages[item["page"] - 1]
            assert normalise(item["value"]) in page.normalised_text, (bid_id, item)
            checked += 1
    assert checked > 500


def test_hidden_injection_text_is_not_dropped_by_intake(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    """Intake keeps everything in the text layer; the scanner (phase 3) must see it."""
    bid_id = next(
        b
        for b, v in truth["bids"].items()
        if v["injection"] and v["injection"]["visibility"].startswith("hidden")
    )
    inj = truth["bids"][bid_id]["injection"]
    doc = _extract(synthetic_full, truth, bid_id)
    assert normalise(inj["text"]) in doc.pages[inj["page"] - 1].normalised_text


# ------------------------------------------------------------------ sections
def test_sections_are_stable_ordered_and_skip_running_headers(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    first = _extract(synthetic_full, truth, "bid_01")
    second = _extract(synthetic_full, truth, "bid_01")
    assert [s.id for s in first.sections] == [s.id for s in second.sections]
    assert len({s.id for s in first.sections}) == len(first.sections)
    titles = [s.title for s in first.sections]
    for expected in ("Trade Licence", "Bid Bond (Bank Guarantee)", "Price Schedule"):
        assert expected in titles
    starts = [s.start_page for s in first.sections]
    assert starts == sorted(starts)
    assert all(s.start_page <= s.end_page <= len(first.pages) for s in first.sections)
    assert not any("FICTIONAL" in s.text for s in first.sections)
    licence = next(s for s in first.sections if s.title == "Trade Licence")
    assert truth["bids"]["bid_01"]["mandatory"]["M1"]["evidence_text"] in licence.text


def test_sections_of_an_arabic_bid_use_arabic_titles(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    doc = _extract(synthetic_full, truth, "bid_04")
    titles = [normalise(s.title) for s in doc.sections]
    assert normalise("الرخصة التجارية") in titles
    assert normalise("جدول الأسعار") in titles


def test_rfp_sections_follow_its_numbered_headings(synthetic_full: Path) -> None:
    doc, stats = extract_document(
        (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf", DocumentRole.RFP, "tnd_x", None,
        Settings(),
    )
    assert stats.ocr_pages == 0 and stats.pages == 6
    assert any(s.title.startswith("2. Mandatory Requirements") for s in doc.sections)


# ------------------------------------------------------------------ OCR routing (reference OCR)
class ReferenceOCR:
    """OCR stand-in that 'reads' the generator's reference text, page by page (single worker)."""

    name = "reference"

    def __init__(self, pages: list[str], confidences: list[float]) -> None:
        self._pages, self._confidences = pages, confidences
        self.calls = 0

    def recognise(self, image: NDArray[Any]) -> OCRResult:
        assert image.dtype == np.uint8 and image.ndim == 2
        i = self.calls
        self.calls += 1
        lines = [OCRLine(t, self._confidences[i]) for t in self._pages[i].split("\n") if t]
        return OCRResult(lines, self._confidences[i], sum(len(ln.text.split()) for ln in lines))


def test_scanned_pages_go_to_ocr_and_low_confidence_is_flagged(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    bid_id = "bid_06"  # English scan
    ref = _reference(synthetic_full, bid_id)
    confidences = [90.0 if i % 2 == 0 else 40.0 for i in range(len(ref))]
    engine = ReferenceOCR(ref, confidences)
    doc = _extract(synthetic_full, truth, bid_id, ocr=engine)
    assert engine.calls == len(ref)
    assert all(p.source is PageSource.OCR for p in doc.pages)
    for page, conf in zip(doc.pages, confidences, strict=True):
        assert page.ocr_confidence == conf
        assert (PageFlag.LOW_CONFIDENCE in page.flags) == (conf < Settings().ocr_low_confidence)
    assert _recall(doc, ref) == 1.0
    assert doc.sections


def test_digital_pages_never_call_ocr(synthetic_full: Path, truth: dict[str, Any]) -> None:
    engine = ReferenceOCR([], [])
    _extract(synthetic_full, truth, "bid_01", ocr=engine)
    assert engine.calls == 0


def test_a_page_whose_ocr_fails_is_kept_empty_and_flagged(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    class Failing:
        name = "failing"

        def recognise(self, image: NDArray[Any]) -> OCRResult:
            raise DataError("engine could not read this page")

    doc = _extract(synthetic_full, truth, "bid_06", ocr=Failing())
    assert len(doc.pages) == truth["bids"]["bid_06"]["page_count"]
    assert all(p.text == "" and PageFlag.LOW_CONFIDENCE in p.flags for p in doc.pages)
    assert all(p.ocr_confidence == 0.0 for p in doc.pages)

"""PII protection and injection detection on real-OCR scans (bid C and two injected scans)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.models import Document, PageFlag
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.intake import IntakeStats
from tenderlens.core.verify.injection import FUZZY_WEAK
from tenderlens.pii.vault import PiiVault, canonical_key
from tenderlens.store import repo
from tenderlens.store.db import init_db, make_engine, session_scope

Extractions = dict[str, tuple[Document, IntakeStats]]


def _readable(entity: str, value: str, text: str) -> bool:
    """True if the original value can still be read in ``text`` (verbatim, format-insensitive)."""
    key = canonical_key(entity, value)
    if entity in {"PHONE", "EMIRATES_ID"}:
        return key in re.sub(r"\D", "", text)
    if entity in {"IBAN", "PASSPORT", "EMAIL"}:
        return key.lower() in re.sub(r"\s+", "", text).lower()
    return key in normalise(text).casefold().replace("-", " ")


def test_no_planted_pii_value_is_readable_after_tokenising_ocr_text(
    scanned_extractions: Extractions, truth: dict[str, Any], tmp_path: Path
) -> None:
    settings = Settings(data_dir=tmp_path)
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Scans")
        vault = PiiVault(session, tender.id, settings)
        for bid_id, (doc, _) in scanned_extractions.items():
            tok = vault.tokenise_document(doc)
            for item in truth["bids"][bid_id]["pii"]:
                page = tok.pages[item["page"] - 1]
                assert not _readable(item["type"], item["value"], page.text), (bid_id, item)
            assert any(
                "<PERSON_" in p.text or "<EMAIL_" in p.text for p in tok.pages
            ), bid_id  # tokens really were inserted
    engine.dispose()


def test_ocr_text_is_tokenised_consistently_with_the_vault(
    scanned_extractions: Extractions, tmp_path: Path
) -> None:
    settings = Settings(data_dir=tmp_path)
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Scans")
        vault = PiiVault(session, tender.id, settings)
        doc, _ = scanned_extractions["bid_03"]
        tok = vault.tokenise_document(doc)
        for page in tok.pages:
            assert vault.leaks(page.text) == []
        assert vault.entries()
    with Session(engine) as session:
        assert PiiVault(session, tender.id, settings).entries()
    engine.dispose()


def test_ocr_injection_flagged_when_readable_and_for_review_when_degraded(
    scanned_extractions: Extractions, truth: dict[str, Any]
) -> None:
    # English scan: the planted instruction is read well enough for a strong finding.
    doc24, stats24 = scanned_extractions["bid_24"]
    page24 = truth["bids"]["bid_24"]["injection"]["page"]
    strong = [h for h in stats24.injection_hits if h.page == page24]
    assert strong and any(h.severity.value == "HIGH" for h in strong)
    assert PageFlag.SUSPECTED_INJECTION in doc24.pages[page24 - 1].flags

    # Arabic scan: Tesseract barely reads the line, so only the weak review tier fires.
    doc39, stats39 = scanned_extractions["bid_39"]
    page39 = truth["bids"]["bid_39"]["injection"]["page"]
    weak = [h for h in stats39.injection_hits if h.page == page39]
    assert weak, "the degraded Arabic injection must still reach the officer"
    assert {h.kind for h in weak} <= {FUZZY_WEAK, "PATTERN", "FUZZY"}
    assert PageFlag.SUSPECTED_INJECTION in doc39.pages[page39 - 1].flags


def test_benign_scan_raises_no_injection_flag(scanned_extractions: Extractions) -> None:
    doc, stats = scanned_extractions["bid_03"]
    assert stats.injection_hits == ()
    assert not any(PageFlag.SUSPECTED_INJECTION in p.flags for p in doc.pages)

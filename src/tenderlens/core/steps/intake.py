"""Intake: PDF -> Document{pages, sections} (spec §6.2).

Text layer first (PyMuPDF), OCR only for pages whose text layer is empty or too short.
Visual-order Arabic text layers are repaired to logical order. Matching text is normalised;
display text is kept as extracted.
"""

from __future__ import annotations

import hashlib
import re
import statistics
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import numpy as np
import pymupdf
from numpy.typing import NDArray
from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.errors import DataError, TenderLensError
from tenderlens.core.models import (
    Document,
    DocumentRole,
    Page,
    PageFlag,
    PageSource,
    Section,
)
from tenderlens.core.normalise import is_visual_arabic, normalise, visual_to_logical
from tenderlens.core.verify.injection import (
    InjectionHit,
    apply_flags,
    scan_document,
    to_risk_flags,
)
from tenderlens.obs.logging import get_logger, log_context
from tenderlens.ocr.base import OCREngine, OCRResult
from tenderlens.store import audit, repo

log = get_logger("tenderlens.intake")

_HEADING_PATTERN = re.compile(
    r"^(\d+(\.\d+)*[.)]\s+\S|(appendix|annex|section)\s+\w|(الملحق|ملحق|القسم)\s+\S)", re.IGNORECASE
)
_DIGITS = re.compile(r"\d+")
_OCR_HEADING_MAX_CHARS = 80
_MIN_PAGES_FOR_BOILERPLATE = 3


@dataclass
class _Line:
    text: str
    size: float = 0.0  # 0 = unknown (OCR)
    page: int = 0
    boilerplate: bool = False


@dataclass(frozen=True)
class IntakeStats:
    pages: int
    text_layer_pages: int
    ocr_pages: int
    low_confidence_pages: int
    mean_ocr_confidence: float | None
    sections: int
    injection_hits: tuple[InjectionHit, ...] = ()


def document_id(tender_id: str, role: DocumentRole, bid_id: str | None, sha256: str) -> str:
    """Deterministic id, so re-uploading the same file to the same slot is idempotent."""
    key = f"{tender_id}|{role.value}|{bid_id or ''}|{sha256}"
    return "doc_" + hashlib.sha256(key.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------- validation
def validate_pdf(data: bytes, filename: str, settings: Settings) -> pymupdf.Document:
    """Open the PDF or raise ``DataError`` (not a PDF, too big, encrypted, corrupt, too long)."""
    if len(data) > settings.max_file_mb * 1024 * 1024:
        raise DataError(f"{filename}: larger than {settings.max_file_mb} MB", filename=filename)
    if b"%PDF-" not in data[:1024]:
        raise DataError(f"{filename}: not a PDF file", filename=filename)
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise DataError(
            f"{filename}: corrupt or unreadable PDF ({exc})", filename=filename
        ) from exc
    if doc.needs_pass or doc.is_encrypted:
        raise DataError(f"{filename}: encrypted PDFs are not accepted", filename=filename)
    if doc.page_count == 0:
        raise DataError(f"{filename}: PDF has no pages", filename=filename)
    if doc.page_count > settings.max_pages:
        raise DataError(
            f"{filename}: {doc.page_count} pages exceeds the limit of {settings.max_pages}",
            filename=filename,
        )
    return doc


# ---------------------------------------------------------------------------- text layer
def _text_layer_lines(page: pymupdf.Page, page_no: int) -> list[_Line]:
    lines: list[_Line] = []
    raw: dict[str, Any] = page.get_text("rawdict")  # type: ignore[no-untyped-call]
    for block in raw["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            chars: list[tuple[float, float, str]] = []
            sizes: list[float] = []
            for span in line["spans"]:
                for ch in span["chars"]:
                    chars.append((float(ch["bbox"][0]), float(ch["bbox"][2]), str(ch["c"])))
                    sizes.append(float(span["size"]))
            if not chars:
                continue
            size = max(set(sizes), key=sizes.count)
            in_order = "".join(c for _, _, c in chars)
            if is_visual_arabic(in_order):
                # MuPDF reorders Arabic runs itself; the glyph x positions are the ground truth
                # for the visual order, which the bidi step then turns back into logical order.
                text = visual_to_logical(_join_by_position(sorted(chars), size))
            else:
                text = in_order
            text = text.strip()
            if text:
                lines.append(_Line(text, size=size, page=page_no))
    return lines


def _join_by_position(chars: list[tuple[float, float, str]], size: float) -> str:
    """Join x-sorted glyphs; a visible gap between separately drawn cells becomes a space."""
    out: list[str] = []
    prev_end: float | None = None
    for x0, x1, c in chars:
        gap = prev_end is not None and x0 - prev_end > 0.25 * size
        if gap and not c.isspace() and out and not out[-1].isspace():
            out.append(" ")
        out.append(c)
        prev_end = max(prev_end, x1) if prev_end is not None else x1
    return "".join(out)


def _ocr_lines(result: OCRResult, page_no: int) -> list[_Line]:
    return [_Line(line.text, page=page_no) for line in result.lines if line.text.strip()]


def _render_gray(page: pymupdf.Page, dpi: int) -> NDArray[Any]:
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width).copy()


# ---------------------------------------------------------------------------- sections
def _boilerplate_keys(pages: list[list[_Line]]) -> set[str]:
    """Running headers/footers: lines (digits masked) that recur on at least half the pages."""
    if len(pages) < _MIN_PAGES_FOR_BOILERPLATE:
        return set()
    counts: Counter[str] = Counter()
    for lines in pages:
        counts.update({_DIGITS.sub("#", normalise(line.text)) for line in lines})
    return {key for key, n in counts.items() if n * 2 >= len(pages) and key}


def _is_heading(line: _Line, body_size: float | None, settings: Settings, first: bool) -> bool:
    text = line.text
    if line.boilerplate or len(text) > settings.heading_max_chars:
        return False
    if _HEADING_PATTERN.match(text):
        return True
    if line.size > 0 and body_size:
        return line.size >= body_size * settings.heading_size_ratio
    # OCR has no font size: the first real line of a page, if short and unfinished, is a title.
    return first and len(text) <= _OCR_HEADING_MAX_CHARS and not text.rstrip().endswith((".", "。"))


def build_sections(doc_id: str, pages: list[list[_Line]], settings: Settings) -> list[Section]:
    keys = _boilerplate_keys(pages)
    sizes = [ln.size for lines in pages for ln in lines if ln.size > 2]
    body_size = statistics.median_low(sizes) if sizes else None
    sections: list[Section] = []
    current: dict[str, Any] | None = None

    def close() -> None:
        if current and current["lines"]:
            sections.append(
                Section(
                    id=f"{doc_id}-s{len(sections) + 1:02d}",
                    title=current["title"],
                    start_page=current["start"],
                    end_page=current["end"],
                    text="\n".join(current["lines"]),
                )
            )

    for lines in pages:
        first = True
        for line in lines:
            line.boilerplate = _DIGITS.sub("#", normalise(line.text)) in keys
            if line.boilerplate:
                continue
            if _is_heading(line, body_size, settings, first):
                close()
                current = {"title": line.text, "start": line.page, "end": line.page,
                           "lines": [line.text]}
            else:
                if current is None:
                    current = {"title": "Document start", "start": line.page,
                               "end": line.page, "lines": []}
                current["lines"].append(line.text)
                current["end"] = line.page
            first = False
    close()
    return sections


# ---------------------------------------------------------------------------- extraction
def extract_document(
    data: bytes,
    filename: str,
    role: DocumentRole,
    tender_id: str,
    bid_id: str | None,
    settings: Settings,
    ocr: OCREngine | None = None,
) -> tuple[Document, IntakeStats]:
    """Extract pages and sections from PDF bytes. Pure: no database, no file store."""
    sha256 = hashlib.sha256(data).hexdigest()
    doc_id = document_id(tender_id, role, bid_id, sha256)
    pdf = validate_pdf(data, filename, settings)

    with log_context(tender_id=tender_id, bid_id=bid_id or "rfp", step="intake"):
        text_lines: dict[int, list[_Line]] = {}
        needs_ocr: list[int] = []
        for index in range(pdf.page_count):
            page_no = index + 1
            try:
                lines = _text_layer_lines(pdf[index], page_no)
            except Exception as exc:
                raise DataError(
                    f"{filename}: page {page_no} is unreadable ({exc})", filename=filename
                ) from exc
            if len(normalise(" ".join(ln.text for ln in lines))) >= settings.text_layer_min_chars:
                text_lines[page_no] = lines
            else:
                needs_ocr.append(page_no)

        ocr_results: dict[int, OCRResult | None] = {}
        if needs_ocr:
            ocr_results = _run_ocr(pdf, needs_ocr, settings, ocr)

        pages: list[Page] = []
        page_lines: list[list[_Line]] = []
        for page_no in range(1, pdf.page_count + 1):
            if page_no in text_lines:
                lines = text_lines[page_no]
                text = "\n".join(ln.text for ln in lines)
                pages.append(
                    Page(number=page_no, text=text, normalised_text=normalise(text),
                         source=PageSource.TEXT_LAYER)
                )
            else:
                result = ocr_results[page_no]
                lines = _ocr_lines(result, page_no) if result else []
                text = "\n".join(ln.text for ln in lines)
                confidence = result.mean_confidence if result else 0.0
                low = confidence < settings.ocr_low_confidence
                flags = [PageFlag.LOW_CONFIDENCE] if low else []
                pages.append(
                    Page(number=page_no, text=text, normalised_text=normalise(text),
                         source=PageSource.OCR, ocr_confidence=round(confidence, 1), flags=flags)
                )
                log.info("page_ocr", page=page_no, confidence=round(confidence, 1),
                         words=result.word_count if result else 0)
            page_lines.append(lines)

        sections = build_sections(doc_id, page_lines, settings)
    document = Document(
        id=doc_id, tender_id=tender_id, bid_id=bid_id, role=role, filename=filename,
        sha256=sha256, pages=pages, sections=sections,
    )
    hits = scan_document(document, data, settings)  # the scanner needs the PDF for hidden text
    apply_flags(document, hits)
    ocr_pages = [p for p in pages if p.source is PageSource.OCR]
    stats = IntakeStats(
        pages=len(pages),
        text_layer_pages=len(pages) - len(ocr_pages),
        ocr_pages=len(ocr_pages),
        low_confidence_pages=sum(PageFlag.LOW_CONFIDENCE in p.flags for p in pages),
        mean_ocr_confidence=(
            round(statistics.fmean(p.ocr_confidence or 0.0 for p in ocr_pages), 1)
            if ocr_pages else None
        ),
        sections=len(sections),
        injection_hits=tuple(hits),
    )
    return document, stats


def _run_ocr(
    pdf: pymupdf.Document, page_numbers: list[int], settings: Settings, engine: OCREngine | None
) -> dict[int, OCRResult | None]:
    if engine is None:
        from tenderlens.ocr.tesseract import TesseractEngine  # imported lazily: needs the binary

        engine = TesseractEngine(settings)
    images = {n: _render_gray(pdf[n - 1], settings.ocr_dpi) for n in page_numbers}

    def one(page_no: int) -> OCRResult | None:
        try:
            return engine.recognise(images[page_no])
        except DataError as exc:
            # A page that cannot be read is kept, empty and flagged LOW_CONFIDENCE (fail visible).
            log.warning("page_ocr_failed", page=page_no, error=exc.message)
            return None

    with ThreadPoolExecutor(max_workers=max(1, settings.ocr_workers)) as pool:
        results = list(pool.map(one, page_numbers))
    return dict(zip(page_numbers, results, strict=True))


# ---------------------------------------------------------------------------- service
def ingest_document(
    session: Session,
    settings: Settings,
    tender_id: str,
    role: DocumentRole,
    data: bytes,
    filename: str,
    bid_id: str | None = None,
    ocr: OCREngine | None = None,
) -> tuple[Document, IntakeStats | None]:
    """Validate, store, extract and persist one document, writing audit events.

    Returns ``(document, stats)``; ``stats`` is ``None`` when the same file was already ingested
    into the same slot (idempotent re-upload: nothing is re-extracted or duplicated).
    A ``DataError`` is recorded in the audit trail and committed before it is re-raised, so the
    failure stays visible even though the caller's transaction rolls back.
    """
    sha256 = hashlib.sha256(data).hexdigest()
    doc_id = document_id(tender_id, role, bid_id, sha256)
    existing = repo.load_document(session, doc_id)
    if existing is not None:
        audit.append_event(session, tender_id, "upload_duplicate",
                           {"document_id": doc_id, "filename": filename, "sha256": sha256})
        return existing, None

    audit.append_event(
        session, tender_id, "upload",
        {"document_id": doc_id, "filename": filename, "sha256": sha256, "bytes": len(data),
         "role": role.value, "bid_id": bid_id},
    )
    try:
        document, stats = extract_document(data, filename, role, tender_id, bid_id, settings, ocr)
    except TenderLensError as exc:
        audit.append_event(
            session, tender_id, "intake_failed",
            {"document_id": doc_id, "filename": filename, "sha256": sha256,
             "error": type(exc).__name__, "reason": exc.message},
        )
        session.commit()
        raise
    repo.store_file(settings, data)
    repo.save_document(session, document)
    audit.append_event(
        session, tender_id, "intake_result",
        {"document_id": doc_id, "pages": stats.pages, "text_layer_pages": stats.text_layer_pages,
         "ocr_pages": stats.ocr_pages, "low_confidence_pages": stats.low_confidence_pages,
         "mean_ocr_confidence": stats.mean_ocr_confidence, "sections": stats.sections,
         "ocr_engine": (ocr.name if ocr else "tesseract") if stats.ocr_pages else None},
    )
    if stats.injection_hits:
        # The vendor's text stays out of the audit payload; the risk rows hold the evidence.
        audit.append_event(
            session, tender_id, "injection_suspected",
            {"document_id": doc_id, "bid_id": bid_id,
             "hits": [{"page": h.page, "kind": h.kind, "rule": h.rule, "severity": h.severity.value}
                      for h in stats.injection_hits]},
        )
        if bid_id is not None:
            for risk in to_risk_flags(list(stats.injection_hits), tender_id, bid_id):
                repo.save_risk(session, risk)
    return document, stats

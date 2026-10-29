"""Repository functions and the SHA-256 addressed file store."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sqlmodel import Session, col, delete, select

from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import (
    Document,
    DocumentRole,
    Page,
    PageFlag,
    PageSource,
    RiskFlag,
    Section,
    Tender,
)
from tenderlens.store import audit
from tenderlens.store.db import (
    CriteriaSetRow,
    DocumentRow,
    FindingRow,
    LlmCacheRow,
    MetricRow,
    OverrideRow,
    PageRow,
    PiiVaultRow,
    RiskRow,
    RunRow,
    SectionRow,
    TenderRow,
)


# ------------------------------------------------------------------ file store
def _file_path(settings: Settings, sha256: str) -> Path:
    return settings.files_dir / sha256[:2] / f"{sha256}.pdf"


def store_file(settings: Settings, data: bytes) -> str:
    """Store bytes under their SHA-256. Identical re-uploads are idempotent."""
    sha256 = hashlib.sha256(data).hexdigest()
    path = _file_path(settings, sha256)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return sha256


def read_file(settings: Settings, sha256: str) -> bytes:
    path = _file_path(settings, sha256)
    if not path.exists():
        raise DataError(f"stored file not found: {sha256}")
    return path.read_bytes()


# ------------------------------------------------------------------ documents
def save_document(session: Session, doc: Document) -> None:
    session.add(
        DocumentRow(
            id=doc.id, tender_id=doc.tender_id, bid_id=doc.bid_id, role=doc.role.value,
            filename=doc.filename, sha256=doc.sha256,
        )
    )
    session.flush()  # the document row must exist before its pages and sections
    for page in doc.pages:
        session.add(
            PageRow(
                document_id=doc.id, number=page.number, text=page.text,
                normalised_text=page.normalised_text, source=page.source.value,
                ocr_confidence=page.ocr_confidence, flags=[f.value for f in page.flags],
            )
        )
    for section in doc.sections:
        session.add(
            SectionRow(
                id=section.id, document_id=doc.id, title=section.title,
                start_page=section.start_page, end_page=section.end_page, text=section.text,
            )
        )
    session.flush()


def load_document(session: Session, document_id: str) -> Document | None:
    row = session.get(DocumentRow, document_id)
    if row is None:
        return None
    pages = session.exec(
        select(PageRow).where(PageRow.document_id == document_id).order_by(col(PageRow.number))
    ).all()
    sections = session.exec(
        select(SectionRow)
        .where(SectionRow.document_id == document_id)
        .order_by(col(SectionRow.start_page), col(SectionRow.id))
    ).all()
    return Document(
        id=row.id, tender_id=row.tender_id, bid_id=row.bid_id, role=DocumentRole(row.role),
        filename=row.filename, sha256=row.sha256,
        pages=[
            Page(
                number=p.number, text=p.text, normalised_text=p.normalised_text,
                source=PageSource(p.source), ocr_confidence=p.ocr_confidence,
                flags=[PageFlag(f) for f in p.flags],
            )
            for p in pages
        ],
        sections=[
            Section(id=s.id, title=s.title, start_page=s.start_page, end_page=s.end_page,
                    text=s.text)
            for s in sections
        ],
    )


# ------------------------------------------------------------------ risks
def save_risk(session: Session, risk: RiskFlag) -> None:
    session.add(
        RiskRow(
            id=risk.id, tender_id=risk.tender_id, bid_id=risk.bid_id, status=risk.status.value,
            payload=risk.model_dump(mode="json"),
        )
    )
    session.flush()


def list_risks(session: Session, tender_id: str, bid_id: str | None = None) -> list[RiskFlag]:
    query = select(RiskRow).where(RiskRow.tender_id == tender_id)
    if bid_id is not None:
        query = query.where(RiskRow.bid_id == bid_id)
    rows = session.exec(query.order_by(col(RiskRow.id)))
    return [RiskFlag.model_validate(row.payload) for row in rows]


# ------------------------------------------------------------------ tenders
def create_tender(session: Session, name: str) -> Tender:
    tender = Tender(name=name)
    session.add(TenderRow(id=tender.id, name=tender.name, created_at=tender.created_at))
    session.flush()
    audit.append_event(session, tender.id, "tender_created", {"name": name})
    return tender


def get_tender(session: Session, tender_id: str) -> Tender | None:
    row = session.get(TenderRow, tender_id)
    return Tender(id=row.id, name=row.name, created_at=row.created_at) if row else None


def list_tenders(session: Session) -> list[Tender]:
    rows = session.exec(select(TenderRow).order_by(col(TenderRow.created_at))).all()
    return [Tender(id=r.id, name=r.name, created_at=r.created_at) for r in rows]


def purge_tender(session: Session, settings: Settings, tender_id: str) -> int:
    """Retention purge: PII vault, stored files and derived content for one tender.

    The tender row and its audit chain remain (the chain holds tokenised data and hashes only)
    and gain a ``tender_purged`` event. Returns the number of stored files removed.
    """
    if session.get(TenderRow, tender_id) is None:
        raise DataError(f"unknown tender: {tender_id}")

    docs = session.exec(select(DocumentRow).where(DocumentRow.tender_id == tender_id)).all()
    doc_ids = [d.id for d in docs]
    shas = {d.sha256 for d in docs}

    if doc_ids:
        session.exec(delete(PageRow).where(col(PageRow.document_id).in_(doc_ids)))
        session.exec(delete(SectionRow).where(col(SectionRow.document_id).in_(doc_ids)))
    session.exec(delete(DocumentRow).where(col(DocumentRow.tender_id) == tender_id))
    session.exec(delete(PiiVaultRow).where(col(PiiVaultRow.tender_id) == tender_id))
    session.exec(delete(CriteriaSetRow).where(col(CriteriaSetRow.tender_id) == tender_id))
    session.exec(delete(FindingRow).where(col(FindingRow.tender_id) == tender_id))
    session.exec(delete(RiskRow).where(col(RiskRow.tender_id) == tender_id))
    session.exec(delete(OverrideRow).where(col(OverrideRow.tender_id) == tender_id))
    session.exec(delete(RunRow).where(col(RunRow.tender_id) == tender_id))
    session.exec(delete(MetricRow).where(col(MetricRow.tender_id) == tender_id))
    session.exec(delete(LlmCacheRow).where(col(LlmCacheRow.tender_id) == tender_id))
    session.flush()

    removed = 0
    for sha in shas:
        still_used = session.exec(select(DocumentRow).where(DocumentRow.sha256 == sha)).first()
        path = _file_path(settings, sha)
        if still_used is None and path.exists():
            path.unlink()
            removed += 1

    audit.append_event(
        session, tender_id, "tender_purged", {"documents": len(doc_ids), "files_removed": removed}
    )
    return removed

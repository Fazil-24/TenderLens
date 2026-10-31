"""Repository functions and the SHA-256 addressed file store."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, delete, select

from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    Document,
    DocumentRole,
    FindingStatus,
    Override,
    Page,
    PageFlag,
    PageSource,
    RiskFlag,
    RiskType,
    RunRecord,
    ScoreFinding,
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


def list_documents(
    session: Session, tender_id: str, role: DocumentRole | None = None
) -> list[Document]:
    query = select(DocumentRow).where(DocumentRow.tender_id == tender_id)
    if role is not None:
        query = query.where(DocumentRow.role == role.value)
    ordered = query.order_by(col(DocumentRow.bid_id), col(DocumentRow.id))
    ids = [row.id for row in session.exec(ordered)]
    return [doc for i in ids if (doc := load_document(session, i)) is not None]


# ------------------------------------------------------------------ criteria
def save_criteria_set(session: Session, criteria: CriteriaSet) -> None:
    session.add(
        CriteriaSetRow(
            tender_id=criteria.tender_id, version=criteria.version,
            payload=criteria.model_dump(mode="json"),
        )
    )
    session.flush()


def latest_criteria_set(session: Session, tender_id: str) -> CriteriaSet | None:
    row = session.exec(
        select(CriteriaSetRow)
        .where(CriteriaSetRow.tender_id == tender_id)
        .order_by(col(CriteriaSetRow.version).desc())
        .limit(1)
    ).first()
    return CriteriaSet.model_validate(row.payload) if row else None


# ------------------------------------------------------------------ findings
COMPLIANCE = "COMPLIANCE"
SCORE = "SCORE"
_REVIEWED = (FindingStatus.APPROVED.value, FindingStatus.OVERRIDDEN.value)


def _item_key(payload: dict[str, Any]) -> str:
    """The requirement or criterion a finding is about."""
    return str(payload.get("item_id") or payload.get("criterion_id"))


def replace_findings(
    session: Session,
    tender_id: str,
    bid_id: str,
    kind: str,
    findings: Sequence[ComplianceFinding | ScoreFinding],
) -> None:
    """Store a bid's findings of one kind.

    A new run replaces the findings no officer has reviewed. Approved or overridden ones are kept
    and their item is not re-evaluated into a duplicate: the officer's decision is not undone.
    """
    reviewed = session.exec(
        select(FindingRow).where(
            col(FindingRow.tender_id) == tender_id,
            col(FindingRow.bid_id) == bid_id,
            col(FindingRow.kind) == kind,
            col(FindingRow.status).in_(_REVIEWED),
        )
    ).all()
    kept_items = {_item_key(r.payload) for r in reviewed}
    session.exec(
        delete(FindingRow).where(
            col(FindingRow.tender_id) == tender_id,
            col(FindingRow.bid_id) == bid_id,
            col(FindingRow.kind) == kind,
            col(FindingRow.status).not_in(_REVIEWED),
        )
    )
    for finding in findings:
        if _item_key(finding.model_dump(mode="json")) in kept_items:
            continue
        session.add(
            FindingRow(
                id=finding.id, tender_id=tender_id, bid_id=bid_id, kind=kind,
                status=finding.status.value, payload=finding.model_dump(mode="json"),
            )
        )
    session.flush()


def list_compliance(
    session: Session, tender_id: str, bid_id: str | None = None
) -> list[ComplianceFinding]:
    return [
        ComplianceFinding.model_validate(r.payload)
        for r in _finding_rows(session, tender_id, bid_id, COMPLIANCE)
    ]


def list_scores(session: Session, tender_id: str, bid_id: str | None = None) -> list[ScoreFinding]:
    return [
        ScoreFinding.model_validate(r.payload)
        for r in _finding_rows(session, tender_id, bid_id, SCORE)
    ]


def _finding_rows(
    session: Session, tender_id: str, bid_id: str | None, kind: str
) -> list[FindingRow]:
    query = select(FindingRow).where(FindingRow.tender_id == tender_id, FindingRow.kind == kind)
    if bid_id is not None:
        query = query.where(FindingRow.bid_id == bid_id)
    return list(session.exec(query.order_by(col(FindingRow.bid_id), col(FindingRow.id))))


# ------------------------------------------------------------------ runs
def save_run(session: Session, record: RunRecord, extra: dict[str, Any] | None = None) -> None:
    payload = {**record.model_dump(mode="json"), **(extra or {})}
    row = session.get(RunRow, record.run_id)
    if row is None:
        session.add(RunRow(run_id=record.run_id, tender_id=record.tender_id, payload=payload))
    else:
        row.payload = payload
        session.add(row)
    session.flush()


def list_runs(session: Session, tender_id: str) -> list[dict[str, Any]]:
    rows = session.exec(select(RunRow).where(RunRow.tender_id == tender_id))
    return sorted((r.payload for r in rows), key=lambda p: str(p.get("started_at", "")))


# ------------------------------------------------------------------ risks
def save_risk(session: Session, risk: RiskFlag) -> None:
    session.add(
        RiskRow(
            id=risk.id, tender_id=risk.tender_id, bid_id=risk.bid_id, status=risk.status.value,
            payload=risk.model_dump(mode="json"),
        )
    )
    session.flush()


def replace_risks(
    session: Session, tender_id: str, bid_id: str, risks: Sequence[RiskFlag]
) -> None:
    """Store a bid's risks from a new run.

    Injection risks come from intake and stay; risks an officer approved or overrode stay and are
    not re-created. Everything else the risk reviewer produced is replaced.
    """
    rows = session.exec(
        select(RiskRow).where(col(RiskRow.tender_id) == tender_id, col(RiskRow.bid_id) == bid_id)
    ).all()
    kept: set[tuple[str, str]] = set()
    for row in rows:
        risk_type = str(row.payload.get("type"))
        if risk_type == RiskType.SUSPECTED_INJECTION.value or row.status in _REVIEWED:
            kept.add((risk_type, str(row.payload.get("description"))))
        else:
            session.delete(row)
    session.flush()
    for risk in risks:
        if risk.type is RiskType.SUSPECTED_INJECTION or (risk.type.value, risk.description) in kept:
            continue
        save_risk(session, risk)


def list_risks(session: Session, tender_id: str, bid_id: str | None = None) -> list[RiskFlag]:
    query = select(RiskRow).where(RiskRow.tender_id == tender_id)
    if bid_id is not None:
        query = query.where(RiskRow.bid_id == bid_id)
    rows = session.exec(query.order_by(col(RiskRow.id)))
    return [RiskFlag.model_validate(row.payload) for row in rows]


# ------------------------------------------------------------------ officer decisions
ReviewItem = ComplianceFinding | ScoreFinding | RiskFlag
RISK = "RISK"


def get_item(session: Session, item_id: str) -> tuple[str, ReviewItem] | None:
    """Find a compliance finding, score finding or risk by id: ``(kind, item)``."""
    row = session.get(FindingRow, item_id)
    if row is not None:
        if row.kind == COMPLIANCE:
            return COMPLIANCE, ComplianceFinding.model_validate(row.payload)
        return SCORE, ScoreFinding.model_validate(row.payload)
    risk_row = session.get(RiskRow, item_id)
    if risk_row is not None:
        return RISK, RiskFlag.model_validate(risk_row.payload)
    return None


def save_item(session: Session, kind: str, item: ReviewItem) -> None:
    """Write back a finding or risk an officer decided on (status and payload)."""
    payload = item.model_dump(mode="json")
    if kind == RISK:
        risk_row = session.get(RiskRow, item.id)
        if risk_row is None:
            raise DataError(f"unknown risk: {item.id}")
        risk_row.status, risk_row.payload = item.status.value, payload
        session.add(risk_row)
    else:
        row = session.get(FindingRow, item.id)
        if row is None:
            raise DataError(f"unknown finding: {item.id}")
        row.status, row.payload = item.status.value, payload
        session.add(row)
    session.flush()


def add_override(session: Session, tender_id: str, override: Override) -> None:
    session.add(
        OverrideRow(
            id=override.id, tender_id=tender_id, finding_id=override.finding_id,
            officer=override.officer, old_value=override.old_value, new_value=override.new_value,
            reason=override.reason, timestamp=override.timestamp,
        )
    )
    session.flush()


def list_overrides(session: Session, tender_id: str) -> list[Override]:
    rows = session.exec(
        select(OverrideRow)
        .where(col(OverrideRow.tender_id) == tender_id)
        .order_by(col(OverrideRow.timestamp))
    )
    return [
        Override(
            id=r.id, finding_id=r.finding_id, officer=r.officer, old_value=r.old_value,
            new_value=r.new_value, reason=r.reason, timestamp=r.timestamp,
        )
        for r in rows
    ]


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

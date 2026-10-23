"""Append-only, hash-chained audit trail (spec §9).

``hash = sha256(prev_hash + payload)``. The payload is canonical JSON that includes the event
type and timestamp, so every field is covered by the chain. One chain per tender.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session, col, select

from tenderlens.core.models import utcnow
from tenderlens.store.db import AuditEventRow

GENESIS_HASH = "0" * 64


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_hash(prev_hash: str, payload: str) -> str:
    return sha256_hex(prev_hash + payload)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    events: int
    broken_at_seq: int | None = None
    reason: str = ""


def append_event(
    session: Session, tender_id: str, event_type: str, data: dict[str, Any] | None = None
) -> AuditEventRow:
    """Append one event to the tender's chain. The caller owns the transaction."""
    last = session.exec(
        select(AuditEventRow)
        .where(AuditEventRow.tender_id == tender_id)
        .order_by(col(AuditEventRow.seq).desc())
        .limit(1)
    ).first()
    prev_hash = last.hash if last else GENESIS_HASH
    seq = (last.seq + 1) if last else 1
    payload = canonical_json(
        {"event_type": event_type, "ts": utcnow().isoformat(), "data": data or {}}
    )
    row = AuditEventRow(
        tender_id=tender_id,
        seq=seq,
        payload=payload,
        prev_hash=prev_hash,
        hash=compute_hash(prev_hash, payload),
    )
    session.add(row)
    session.flush()
    return row


def list_events(session: Session, tender_id: str) -> list[AuditEventRow]:
    return list(
        session.exec(
            select(AuditEventRow)
            .where(AuditEventRow.tender_id == tender_id)
            .order_by(col(AuditEventRow.seq))
        ).all()
    )


def verify_chain(session: Session, tender_id: str) -> VerifyResult:
    """Recompute the whole chain; report the first event that does not match."""
    expected_prev = GENESIS_HASH
    events = list_events(session, tender_id)
    for expected_seq, row in enumerate(events, start=1):
        if row.seq != expected_seq:
            return VerifyResult(False, len(events), row.seq, "sequence gap or reordering")
        if row.prev_hash != expected_prev:
            return VerifyResult(False, len(events), row.seq, "prev_hash does not match")
        if compute_hash(row.prev_hash, row.payload) != row.hash:
            return VerifyResult(False, len(events), row.seq, "hash does not match payload")
        expected_prev = row.hash
    return VerifyResult(True, len(events))

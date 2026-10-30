"""SQLModel tables and engine setup. SQLite now, Postgres-ready (no SQLite-only types)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, Connection, Engine, UniqueConstraint, event, text
from sqlmodel import Field, Session, SQLModel, create_engine

from tenderlens.config import Settings, get_settings
from tenderlens.core.errors import FatalError
from tenderlens.core.models import utcnow


class TenderRow(SQLModel, table=True):
    __tablename__ = "tenders"
    id: str = Field(primary_key=True)
    name: str
    created_at: datetime = Field(default_factory=utcnow)


class DocumentRow(SQLModel, table=True):
    __tablename__ = "documents"
    id: str = Field(primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    bid_id: str | None = Field(default=None, index=True)
    role: str
    filename: str
    sha256: str = Field(index=True)


class PageRow(SQLModel, table=True):
    __tablename__ = "pages"
    id: int | None = Field(default=None, primary_key=True)
    document_id: str = Field(index=True, foreign_key="documents.id")
    number: int
    text: str
    normalised_text: str
    source: str
    ocr_confidence: float | None = None
    flags: list[str] = Field(default_factory=list, sa_column=Column(JSON))


class SectionRow(SQLModel, table=True):
    __tablename__ = "sections"
    id: str = Field(primary_key=True)
    document_id: str = Field(index=True, foreign_key="documents.id")
    title: str
    start_page: int
    end_page: int
    text: str = ""


class CriteriaSetRow(SQLModel, table=True):
    __tablename__ = "criteria_sets"
    id: int | None = Field(default=None, primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    version: int
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class FindingRow(SQLModel, table=True):
    """Compliance and score findings; ``kind`` is ``COMPLIANCE`` or ``SCORE``."""

    __tablename__ = "findings"
    id: str = Field(primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    bid_id: str = Field(index=True)
    kind: str
    status: str = Field(index=True)
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class RiskRow(SQLModel, table=True):
    __tablename__ = "risks"
    id: str = Field(primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    bid_id: str = Field(index=True)
    status: str
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class OverrideRow(SQLModel, table=True):
    __tablename__ = "overrides"
    id: str = Field(primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    finding_id: str = Field(index=True)
    officer: str
    old_value: str
    new_value: str
    reason: str
    timestamp: datetime


class RunRow(SQLModel, table=True):
    __tablename__ = "runs"
    run_id: str = Field(primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class PiiVaultRow(SQLModel, table=True):
    """Reversible pseudonymisation map, scoped to a tender. Local only; purged with the tender."""

    __tablename__ = "pii_vault"
    __table_args__ = (UniqueConstraint("tender_id", "entity_type", "key", name="uq_vault_key"),)
    id: int | None = Field(default=None, primary_key=True)
    tender_id: str = Field(index=True, foreign_key="tenders.id")
    entity_type: str
    token: str
    key: str  # canonical form: the same person/number gets the same token
    value: str  # first surface form seen


class LlmCacheRow(SQLModel, table=True):
    """Valid LLM answers keyed by (prompt id, prompt version, model id, input hash)."""

    __tablename__ = "llm_cache"
    key: str = Field(primary_key=True)
    tender_id: str = Field(index=True)  # who created it, so a purge can remove it
    prompt_id: str
    prompt_version: int
    model_id: str
    input_hash: str
    output: str  # the validated result as JSON (tokenised content only)
    provider: str  # who served it originally
    input_tokens: int = 0
    output_tokens: int = 0
    created_at: datetime = Field(default_factory=utcnow)


class MetricRow(SQLModel, table=True):
    __tablename__ = "metrics"
    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(index=True)
    tender_id: str = Field(index=True)
    name: str
    value: float
    labels: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    recorded_at: datetime = Field(default_factory=utcnow)


class AuditEventRow(SQLModel, table=True):
    """Append-only, hash-chained per tender (see ``store/audit.py``)."""

    __tablename__ = "audit_events"
    __table_args__ = (UniqueConstraint("tender_id", "seq", name="uq_audit_tender_seq"),)
    id: int | None = Field(default=None, primary_key=True)
    tender_id: str = Field(index=True)
    seq: int
    payload: str
    prev_hash: str
    hash: str


# SQLite-level guard: audit rows can never be updated or deleted, even by buggy code.
_APPEND_ONLY_TRIGGERS = tuple(
    f"CREATE TRIGGER IF NOT EXISTS audit_events_no_{op.lower()} BEFORE {op} ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END"
    for op in ("UPDATE", "DELETE")
)


def _create_append_only_triggers(target: Any, connection: Connection, **kw: Any) -> None:
    if connection.dialect.name == "sqlite":
        for statement in _APPEND_ONLY_TRIGGERS:
            connection.execute(text(statement))


_audit_table = AuditEventRow.__table__  # type: ignore[attr-defined]
event.listen(_audit_table, "after_create", _create_append_only_triggers)


def make_engine(settings: Settings | None = None) -> Engine:
    cfg = settings or get_settings()
    try:
        if cfg.db_url.startswith("sqlite"):
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            # The pipeline runs two branches per bid in threads; all session access is serialised
            # by a lock, so sharing the connection across threads is safe.
            return create_engine(cfg.db_url, connect_args={"check_same_thread": False})
        return create_engine(cfg.db_url)
    except Exception as exc:  # misconfigured URL or unwritable directory
        raise FatalError(f"database unavailable: {exc}") from exc


def init_db(engine: Engine) -> None:
    try:
        SQLModel.metadata.create_all(engine)
    except Exception as exc:
        raise FatalError(f"database unavailable: {exc}") from exc


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise

"""Minimal HTTP API (spec §14): a thin layer over the same service functions as the CLI and UI.

No authentication or roles: those are out of scope for the proof of concept (PRODUCTION_PATH).
Responses carry tokenised text only; PII is restored in the UI, not here.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import Engine
from sqlmodel import Session

from tenderlens.config import Settings, get_settings
from tenderlens.core import service
from tenderlens.core.errors import DataError, FatalError, TenderLensError
from tenderlens.core.models import DocumentRole
from tenderlens.core.pipeline import run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.store import repo
from tenderlens.store.db import init_db, make_engine

NOTICE = "Award decisions rest with the evaluation committee. This system never ranks bids."


def get_session(request: Request) -> Iterator[Session]:
    """One session per request: committed if the handler returns, rolled back if it raises."""
    session = Session(request.app.state.engine)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


Db = Annotated[Session, Depends(get_session)]


class TenderIn(BaseModel):
    name: str = Field(min_length=1)


class RunIn(BaseModel):
    offline: bool | None = Field(
        default=None, description="Override TENDERLENS_OFFLINE for this run; omit to use .env."
    )
    rebuild_criteria: bool = False


class ApproveIn(BaseModel):
    officer: str = Field(min_length=1)


class OverrideIn(BaseModel):
    officer: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    new_value: str = Field(
        description="Compliance: PASS | FAIL | NOT_FOUND. Score: a whole number. Risk: DISMISSED."
    )


def _http(exc: TenderLensError) -> HTTPException:
    if isinstance(exc, DataError):
        code = 404 if exc.message.startswith("unknown") else 422
    else:
        code = 500
    return HTTPException(status_code=code, detail=exc.message)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    engine: Engine = make_engine(cfg)
    init_db(engine)
    api = FastAPI(title="TenderLens API", version="0.1.0", description=NOTICE)

    api.state.engine = engine

    def _tender(session: Session, tender_id: str) -> None:
        if repo.get_tender(session, tender_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown tender: {tender_id}")

    @api.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "offline": cfg.offline, "notice": NOTICE}

    @api.post("/tenders", status_code=201)
    def create_tender(body: TenderIn, session: Db) -> dict[str, str]:
        tender = repo.create_tender(session, body.name.strip())
        return {"id": tender.id, "name": tender.name}

    @api.post("/tenders/{tender_id}/documents", status_code=201)
    async def add_document(
        tender_id: str,
        session: Db,
        file: Annotated[UploadFile, File()],
        role: Annotated[DocumentRole, Form()] = DocumentRole.BID,
        bid_id: Annotated[str | None, Form()] = None,
    ) -> dict[str, Any]:
        _tender(session, tender_id)
        data = await file.read()
        name = file.filename or "upload.pdf"
        effective = None if role is DocumentRole.RFP else (bid_id or name.rsplit(".", 1)[0])
        try:
            document, stats = ingest_document(
                session, cfg, tender_id, role, data, name, effective
            )
        except TenderLensError as exc:
            raise _http(exc) from exc
        out: dict[str, Any] = {
            "document_id": document.id, "role": document.role.value, "bid_id": document.bid_id,
            "filename": document.filename, "already_ingested": stats is None,
        }
        if stats is not None:
            out["pages"] = stats.pages
            out["ocr_pages"] = stats.ocr_pages
            out["low_confidence_pages"] = stats.low_confidence_pages
        return out

    @api.post("/tenders/{tender_id}/runs", status_code=201)
    def start_run(tender_id: str, body: RunIn, session: Db) -> dict[str, Any]:
        _tender(session, tender_id)
        run_settings = (
            cfg if body.offline is None else cfg.model_copy(update={"offline": body.offline})
        )
        try:
            summary = run_evaluation(session, run_settings, tender_id, body.rebuild_criteria)
        except TenderLensError as exc:
            raise _http(exc) from exc
        return {
            "run_id": summary.record.run_id,
            "criteria_version": summary.criteria.version,
            "models": summary.record.model_ids,
            "bids": [
                {"bid_id": o.bid_id, "status": o.status, "needs_review": o.needs_review,
                 "errors": o.errors}
                for o in summary.outcomes
            ],
            "counters": summary.counters,
        }

    @api.get("/tenders/{tender_id}/findings")
    def findings(tender_id: str, session: Db, bid_id: str | None = None) -> dict[str, Any]:
        _tender(session, tender_id)
        return {
            "notice": NOTICE,
            "compliance": [
                f.model_dump(mode="json") for f in repo.list_compliance(session, tender_id, bid_id)
            ],
            "scores": [
                f.model_dump(mode="json") for f in repo.list_scores(session, tender_id, bid_id)
            ],
            "risks": [
                f.model_dump(mode="json") for f in repo.list_risks(session, tender_id, bid_id)
            ],
            "needs_review": [
                {"id": e.item_id, "kind": e.kind, "bid_id": e.bid_id, "item": e.label,
                 "reasons": list(e.reasons)}
                for e in service.review_queue(session, tender_id)
                if bid_id is None or e.bid_id == bid_id
            ],
        }

    def _decide(session: Session, finding_id: str, **kw: Any) -> dict[str, Any]:
        try:
            result = service.decide(session, cfg, finding_id, **kw)
        except TenderLensError as exc:
            raise _http(exc) from exc
        return {
            "id": result.item_id, "kind": result.kind, "bid_id": result.bid_id,
            "status": result.status.value, "old_value": result.old_value,
            "new_value": result.new_value, "override_id": result.override_id,
        }

    @api.post("/findings/{finding_id}/override")
    def override(finding_id: str, body: OverrideIn, session: Db) -> dict[str, Any]:
        return _decide(
            session, finding_id, action=service.Action.OVERRIDE, officer=body.officer,
            reason=body.reason, new_value=body.new_value,
        )

    @api.post("/findings/{finding_id}/approve")
    def approve(finding_id: str, body: ApproveIn, session: Db) -> dict[str, Any]:
        return _decide(session, finding_id, action=service.Action.APPROVE, officer=body.officer)

    @api.exception_handler(FatalError)
    async def _fatal(request: Any, exc: FatalError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=500, content={"detail": exc.message})

    return api

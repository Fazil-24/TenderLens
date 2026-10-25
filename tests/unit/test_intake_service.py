"""ingest_document: storage, idempotency, audit trail, failure visibility, and the CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select
from typer.testing import CliRunner

from tenderlens.cli import app
from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import DocumentRole
from tenderlens.core.steps.intake import document_id, ingest_document
from tenderlens.store import audit, repo
from tenderlens.store.db import (
    DocumentRow,
    PageRow,
    SectionRow,
    init_db,
    make_engine,
    session_scope,
)

runner = CliRunner()


def _event_types(session: Session, tender_id: str) -> list[str]:
    return [json.loads(e.payload)["event_type"] for e in audit.list_events(session, tender_id)]


def test_ingest_stores_file_rows_and_audit_events(
    engine: Engine, settings: Settings, synthetic_demo: Path
) -> None:
    data = (synthetic_demo / "bids" / "bid_01.pdf").read_bytes()
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
        doc, stats = ingest_document(
            s, settings, tender.id, DocumentRole.BID, data, "bid_01.pdf", "bid_01"
        )
    assert stats is not None and stats.ocr_pages == 0 and stats.pages == len(doc.pages)
    assert repo.read_file(settings, doc.sha256) == data
    with Session(engine) as s:
        loaded = repo.load_document(s, doc.id)
        assert loaded == doc  # lossless round trip through the database
        assert _event_types(s, tender.id) == ["tender_created", "upload", "intake_result"]
        assert audit.verify_chain(s, tender.id).ok
        result = json.loads(audit.list_events(s, tender.id)[-1].payload)["data"]
        assert result["pages"] == stats.pages and result["ocr_engine"] is None


def test_reuploading_the_same_file_is_idempotent(
    engine: Engine, settings: Settings, synthetic_demo: Path
) -> None:
    data = (synthetic_demo / "bids" / "bid_01.pdf").read_bytes()
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
        first, _ = ingest_document(s, settings, tender.id, DocumentRole.BID, data, "a.pdf", "b1")
    with session_scope(engine) as s:
        second, stats = ingest_document(
            s, settings, tender.id, DocumentRole.BID, data, "a.pdf", "b1"
        )
    assert stats is None and second == first
    with Session(engine) as s:
        assert len(s.exec(select(DocumentRow)).all()) == 1
        assert len(s.exec(select(PageRow)).all()) == len(first.pages)
        assert len(s.exec(select(SectionRow)).all()) == len(first.sections)
        assert _event_types(s, tender.id).count("upload_duplicate") == 1
    assert len(list(settings.files_dir.rglob("*.pdf"))) == 1


def test_same_file_in_another_slot_is_a_new_document_but_one_stored_file(
    engine: Engine, settings: Settings, synthetic_demo: Path
) -> None:
    data = (synthetic_demo / "bids" / "bid_01.pdf").read_bytes()
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
        a, _ = ingest_document(s, settings, tender.id, DocumentRole.BID, data, "x.pdf", "b1")
        b, _ = ingest_document(s, settings, tender.id, DocumentRole.BID, data, "x.pdf", "b2")
    assert a.id != b.id and a.sha256 == b.sha256
    assert len(list(settings.files_dir.rglob("*.pdf"))) == 1
    assert a.id == document_id(tender.id, DocumentRole.BID, "b1", a.sha256)


def test_a_failed_document_is_recorded_in_the_audit_trail(
    engine: Engine, settings: Settings, synthetic_demo: Path
) -> None:
    broken = (synthetic_demo / "bids" / "bid_01.pdf").read_bytes()[:300]
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
    with pytest.raises(DataError), session_scope(engine) as s:
        ingest_document(s, settings, tender.id, DocumentRole.BID, broken, "broken.pdf", "b1")
    with Session(engine) as s:
        assert _event_types(s, tender.id) == ["tender_created", "upload", "intake_failed"]
        failure = json.loads(audit.list_events(s, tender.id)[-1].payload)["data"]
        assert failure["error"] == "DataError" and "broken.pdf" in failure["reason"]
        assert s.exec(select(DocumentRow)).first() is None  # nothing half-saved
        assert audit.verify_chain(s, tender.id).ok
    assert not list(settings.files_dir.rglob("*.pdf"))  # a rejected file is not kept


def test_one_bad_document_does_not_stop_the_next(
    engine: Engine, settings: Settings, synthetic_demo: Path
) -> None:
    good = (synthetic_demo / "bids" / "bid_02.pdf").read_bytes()
    bad = good[:300]
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
    with pytest.raises(DataError), session_scope(engine) as s:
        ingest_document(s, settings, tender.id, DocumentRole.BID, bad, "bad.pdf", "b1")
    with session_scope(engine) as s:
        doc, stats = ingest_document(s, settings, tender.id, DocumentRole.BID, good, "ok.pdf", "b2")
    assert stats is not None and doc.pages


# ------------------------------------------------------------------ CLI
def _cli_tender(cli_env: Path) -> str:
    result = runner.invoke(app, ["tender", "create", "Demo tender"])
    assert result.exit_code == 0
    return result.output.strip()


def test_cli_ingest_reports_a_summary_and_is_idempotent(
    cli_env: Path, synthetic_demo: Path
) -> None:
    tender_id = _cli_tender(cli_env)
    bid = str(synthetic_demo / "bids" / "bid_01.pdf")
    first = runner.invoke(app, ["ingest", bid, "--tender", tender_id, "--bid-id", "A"])
    assert first.exit_code == 0 and "text_layer=15" in first.output and "ocr=0" in first.output
    again = runner.invoke(app, ["ingest", bid, "--tender", tender_id, "--bid-id", "A"])
    assert again.exit_code == 0 and "already ingested" in again.output
    rfp = runner.invoke(
        app, ["ingest", str(synthetic_demo / "rfp.pdf"), "--tender", tender_id, "--role", "rfp"]
    )
    assert rfp.exit_code == 0 and "pages=6" in rfp.output
    verify = runner.invoke(app, ["audit", "verify", tender_id])
    assert verify.exit_code == 0 and "chain intact" in verify.output


def test_cli_ingest_fails_clearly(cli_env: Path, synthetic_demo: Path, tmp_path: Path) -> None:
    tender_id = _cli_tender(cli_env)
    broken = tmp_path / "broken.pdf"
    broken.write_bytes((synthetic_demo / "bids" / "bid_01.pdf").read_bytes()[:300])
    bad = runner.invoke(app, ["ingest", str(broken), "--tender", tender_id])
    assert bad.exit_code == 1 and "error:" in bad.output
    unknown = runner.invoke(
        app, ["ingest", str(synthetic_demo / "rfp.pdf"), "--tender", "tnd_nope"]
    )
    assert unknown.exit_code == 1 and "unknown tender" in unknown.output
    engine = make_engine(Settings(data_dir=cli_env))
    init_db(engine)
    with Session(engine) as s:  # the failure is in the audit trail
        assert "intake_failed" in _event_types(s, tender_id)
    engine.dispose()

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
from tenderlens.obs.logging import configure_logging, get_logger, log_context
from tenderlens.store import audit, repo
from tenderlens.store.db import (
    DocumentRow,
    PiiVaultRow,
    TenderRow,
    init_db,
    make_engine,
    session_scope,
)

runner = CliRunner()


def test_file_store_is_content_addressed_and_idempotent(settings: Settings) -> None:
    sha1 = repo.store_file(settings, b"%PDF-1.7 hello")
    sha2 = repo.store_file(settings, b"%PDF-1.7 hello")
    assert sha1 == sha2
    assert repo.read_file(settings, sha1) == b"%PDF-1.7 hello"
    assert len(list(settings.files_dir.rglob("*.pdf"))) == 1
    with pytest.raises(DataError):
        repo.read_file(settings, "0" * 64)


def _tender_with_content(engine: Engine, settings: Settings) -> str:
    with session_scope(engine) as s:
        tender = repo.create_tender(s, "Demo")
        sha = repo.store_file(settings, b"%PDF-1.7 data")
        s.add(
            DocumentRow(id="doc_1", tender_id=tender.id, role="BID", filename="a.pdf", sha256=sha)
        )
        s.add(PiiVaultRow(tender_id=tender.id, entity_type="PERSON", token="<PERSON_1>", value="X"))
        return tender.id


def test_purge_removes_content_but_keeps_valid_audit_chain(
    engine: Engine, settings: Settings
) -> None:
    tid = _tender_with_content(engine, settings)
    with session_scope(engine) as s:
        assert repo.purge_tender(s, settings, tid) == 1
    with Session(engine) as s:
        assert s.exec(select(PiiVaultRow)).first() is None
        assert s.exec(select(DocumentRow)).first() is None
        assert s.get(TenderRow, tid) is not None
        events = audit.list_events(s, tid)
        assert json.loads(events[-1].payload)["event_type"] == "tender_purged"
        assert audit.verify_chain(s, tid).ok
    assert not list(settings.files_dir.rglob("*.pdf"))


def test_purge_keeps_file_shared_with_another_tender(engine: Engine, settings: Settings) -> None:
    first = _tender_with_content(engine, settings)
    with session_scope(engine) as s:
        other = repo.create_tender(s, "Other")
        sha = repo.store_file(settings, b"%PDF-1.7 data")
        s.add(DocumentRow(id="doc_2", tender_id=other.id, role="BID", filename="a.pdf", sha256=sha))
    with session_scope(engine) as s:
        assert repo.purge_tender(s, settings, first) == 0
    assert len(list(settings.files_dir.rglob("*.pdf"))) == 1


def test_purge_unknown_tender_raises(engine: Engine, settings: Settings) -> None:
    with Session(engine) as s, pytest.raises(DataError):
        repo.purge_tender(s, settings, "nope")


def test_log_lines_are_json_with_context(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    with log_context(run_id="run_1", tender_id="tnd_1", step="intake", attempt=2):
        get_logger().info("page_done", page=3)
    line = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert line["event"] == "page_done"
    assert (line["run_id"], line["tender_id"], line["step"], line["attempt"]) == (
        "run_1", "tnd_1", "intake", 2,
    )
    with pytest.raises(ValueError), log_context(bogus=1):
        pass


def test_cli_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("ingest", "run", "report", "audit", "purge", "eval"):
        assert command in result.output


def test_cli_unimplemented_command_fails_loudly() -> None:
    result = runner.invoke(app, ["eval"])
    assert result.exit_code == 2


def test_cli_audit_verify_ok_tampered_and_unknown(cli_env: Path) -> None:
    settings = Settings(data_dir=cli_env)
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as s:
        tid = repo.create_tender(s, "Demo").id
        audit.append_event(s, tid, "upload", {"file": "a.pdf"})

    ok = runner.invoke(app, ["audit", "verify", tid])
    assert ok.exit_code == 0 and "2 audit events" in ok.output

    assert runner.invoke(app, ["audit", "verify", "missing"]).exit_code == 1

    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER audit_events_no_update"))
        conn.execute(text("UPDATE audit_events SET payload = '{}' WHERE seq = 2"))
    bad = runner.invoke(app, ["audit", "verify", tid])
    assert bad.exit_code == 1
    engine.dispose()


def test_cli_purge(cli_env: Path) -> None:
    settings = Settings(data_dir=cli_env)
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as s:
        tid = repo.create_tender(s, "Demo").id
    assert runner.invoke(app, ["purge", tid], input="n\n").exit_code == 1  # aborted
    done = runner.invoke(app, ["purge", tid, "--yes"])
    assert done.exit_code == 0 and "Purged" in done.output
    assert runner.invoke(app, ["purge", "missing", "--yes"]).exit_code == 1
    engine.dispose()

"""Command line interface (spec §14). Commands for later phases fail loudly until implemented."""

from __future__ import annotations

from pathlib import Path
from typing import NoReturn

import typer

from tenderlens.config import get_settings
from tenderlens.core.errors import DataError, FatalError, TenderLensError
from tenderlens.core.models import DocumentRole
from tenderlens.core.steps.intake import ingest_document
from tenderlens.obs.logging import configure_logging
from tenderlens.store import audit, repo
from tenderlens.store.db import init_db, make_engine, session_scope

app = typer.Typer(
    help="TenderLens: agentic tender evaluation proof of concept.", no_args_is_help=True
)
audit_app = typer.Typer(help="Audit trail commands.", no_args_is_help=True)
tender_app = typer.Typer(help="Tender commands.", no_args_is_help=True)
app.add_typer(audit_app, name="audit")
app.add_typer(tender_app, name="tender")


@app.callback()
def _main() -> None:
    configure_logging(get_settings().log_level)


def _not_implemented(command: str, phase: int) -> NoReturn:
    typer.echo(
        f"`tenderlens {command}` is not implemented yet (planned for phase {phase}).", err=True
    )
    raise typer.Exit(code=2)


def _fail(exc: TenderLensError) -> NoReturn:
    typer.echo(f"error: {exc.message}", err=True)
    raise typer.Exit(code=1) from exc


@tender_app.command("create")
def tender_create(name: str) -> None:
    """Create a tender and print its id."""
    try:
        engine = make_engine()
        init_db(engine)
        with session_scope(engine) as session:
            tender = repo.create_tender(session, name)
    except FatalError as exc:
        _fail(exc)
    typer.echo(tender.id)


@app.command()
def ingest(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),
    tender: str = typer.Option(..., "--tender", help="Tender id (see `tender create`)."),
    role: DocumentRole = typer.Option(DocumentRole.BID, "--role", case_sensitive=False),
    bid_id: str | None = typer.Option(None, "--bid-id", help="Bid id (default: file name)."),
) -> None:
    """Ingest one PDF (the RFP or a bid): text layer, OCR fallback, sections."""
    settings = get_settings()
    effective_bid = None if role is DocumentRole.RFP else (bid_id or file.stem)
    try:
        engine = make_engine(settings)
        init_db(engine)
        with session_scope(engine) as session:
            if repo.get_tender(session, tender) is None:
                raise DataError(f"unknown tender: {tender}")
            document, stats = ingest_document(
                session, settings, tender, role, file.read_bytes(), file.name, effective_bid
            )
    except (DataError, FatalError) as exc:
        _fail(exc)
    if stats is None:
        typer.echo(f"{file.name}: already ingested ({document.id}); nothing to do.")
        return
    confidence = f"{stats.mean_ocr_confidence}" if stats.mean_ocr_confidence is not None else "-"
    typer.echo(
        f"{file.name}: {document.id}  pages={stats.pages} text_layer={stats.text_layer_pages} "
        f"ocr={stats.ocr_pages} (mean confidence {confidence}, low-confidence "
        f"{stats.low_confidence_pages}) sections={stats.sections}"
    )


llm_app = typer.Typer(help="LLM layer commands.", no_args_is_help=True)
app.add_typer(llm_app, name="llm")


@llm_app.command("check")
def llm_check(
    file: Path = typer.Argument(
        Path("data/synthetic/bids/bid_01.pdf"), exists=True, dir_okay=False,
        help="A synthetic bid PDF (make data).",
    ),
    online: bool = typer.Option(
        False, "--online/--offline",
        help="--online sends the (tokenised) licence page to the configured provider.",
    ),
) -> None:
    """End-to-end check: read the licence page of a bid through the full LLM stack."""
    from tenderlens.llm.checks import run_licence_check

    settings = get_settings().model_copy(update={"offline": not online})
    try:
        typer.echo(run_licence_check(settings, file))
    except (DataError, FatalError) as exc:
        _fail(exc)


@app.command()
def run(tender_id: str) -> None:
    """Run the evaluation pipeline for a tender."""
    _not_implemented("run", 5)


@app.command()
def report(tender_id: str) -> None:
    """Export the evaluation memo for a tender."""
    _not_implemented("report", 6)


@app.command("eval")
def eval_() -> None:
    """Run the evaluation harness."""
    _not_implemented("eval", 8)


@audit_app.command("verify")
def audit_verify(tender_id: str) -> None:
    """Verify the hash chain of a tender's audit trail."""
    try:
        engine = make_engine()
        init_db(engine)
        with session_scope(engine) as session:
            if repo.get_tender(session, tender_id) is None:
                raise DataError(f"unknown tender: {tender_id}")
            result = audit.verify_chain(session, tender_id)
    except (DataError, FatalError) as exc:
        _fail(exc)
    if result.ok:
        typer.echo(f"OK: {result.events} audit events, chain intact.")
        return
    typer.echo(
        f"TAMPERING DETECTED at seq {result.broken_at_seq}: {result.reason} "
        f"({result.events} events checked).",
        err=True,
    )
    raise typer.Exit(code=1)


@app.command()
def purge(
    tender_id: str,
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt."),
) -> None:
    """Delete the PII vault, stored files and derived data for a tender (audit chain is kept)."""
    if not yes:
        typer.confirm(f"Permanently purge all stored content for {tender_id}?", abort=True)
    settings = get_settings()
    try:
        engine = make_engine(settings)
        init_db(engine)
        with session_scope(engine) as session:
            removed = repo.purge_tender(session, settings, tender_id)
    except (DataError, FatalError) as exc:
        _fail(exc)
    typer.echo(f"Purged {tender_id}: {removed} stored file(s) removed.")

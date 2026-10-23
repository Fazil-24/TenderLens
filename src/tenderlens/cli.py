"""Command line interface (spec §14). Commands for later phases fail loudly until implemented."""

from __future__ import annotations

from typing import NoReturn

import typer

from tenderlens.config import get_settings
from tenderlens.core.errors import DataError, FatalError
from tenderlens.obs.logging import configure_logging
from tenderlens.store import audit, repo
from tenderlens.store.db import init_db, make_engine, session_scope

app = typer.Typer(
    help="TenderLens: agentic tender evaluation proof of concept.", no_args_is_help=True
)
audit_app = typer.Typer(help="Audit trail commands.", no_args_is_help=True)
app.add_typer(audit_app, name="audit")


@app.callback()
def _main() -> None:
    configure_logging(get_settings().log_level)


def _not_implemented(command: str, phase: int) -> NoReturn:
    typer.echo(
        f"`tenderlens {command}` is not implemented yet (planned for phase {phase}).", err=True
    )
    raise typer.Exit(code=2)


@app.command()
def ingest() -> None:
    """Ingest an RFP and bids for a tender."""
    _not_implemented("ingest", 2)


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
        typer.echo(f"error: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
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
        typer.echo(f"error: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Purged {tender_id}: {removed} stored file(s) removed.")

"""Command line interface (spec §14). Commands for later phases fail loudly until implemented."""

from __future__ import annotations

import sys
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
    # Arabic text in findings and errors must never crash a command on a legacy console encoding
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")
    configure_logging(get_settings().log_level)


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
def run(
    tender_id: str,
    online: bool | None = typer.Option(
        None, "--online/--offline",
        help="--online sends tokenised text to the configured provider; default: .env setting.",
    ),
    rebuild_criteria: bool = typer.Option(
        False, "--rebuild-criteria", help="Extract the criteria again (new version)."
    ),
    batch: bool = typer.Option(
        False, "--batch", help="4 model calls per bid instead of 13 (for free-tier keys)."
    ),
) -> None:
    """Run the evaluation pipeline (criteria, compliance, scoring, routing) for a tender."""
    from tenderlens.core.pipeline import run_evaluation

    settings = get_settings()
    if online is not None:
        settings = settings.model_copy(update={"offline": not online})
    if batch:
        settings = settings.model_copy(update={"batch_judgments": True})
    try:
        engine = make_engine(settings)
        init_db(engine)
        with session_scope(engine) as session:
            if repo.get_tender(session, tender_id) is None:
                raise DataError(f"unknown tender: {tender_id}")
            summary = run_evaluation(session, settings, tender_id, rebuild_criteria)
    except (DataError, FatalError) as exc:
        _fail(exc)
    mode = "offline (rule-based stand-in)" if settings.offline else "online"
    models = ", ".join(summary.record.model_ids)
    typer.echo(f"run {summary.record.run_id} [{mode}]  models: {models}")
    typer.echo(
        f"criteria v{summary.criteria.version}: {len(summary.criteria.mandatory)} mandatory, "
        f"{len(summary.criteria.weighted)} weighted"
    )
    for outcome in summary.outcomes:
        verdicts = " ".join(
            f"{f.item_id}={f.verdict.value if f.verdict else '?'}"
            f"{'*' if f.status.value == 'NEEDS_REVIEW' else ''}"
            for f in outcome.compliance
        )
        typer.echo(
            f"  {outcome.bid_id}: {outcome.status}  needs_review={outcome.needs_review}  "
            f"{verdicts}  ({outcome.seconds}s)"
        )
        for error in outcome.errors:
            typer.echo(f"    ! {error}")
    usage = summary.record.token_usage
    typer.echo(
        f"tokens {usage.get('input', 0)} in / {usage.get('output', 0)} out, "
        f"est. cost ${summary.record.cost_estimate_usd:.4f}, "
        f"{summary.record.timings_s['total']}s   (* = needs review)"
    )


@app.command()
def report(
    tender_id: str,
    out: Path = typer.Option(
        None, "--out", "-o",
        help="Where to write the .docx (default: <data dir>/memo_<tender>.docx).",
    ),
    online: bool | None = typer.Option(
        None, "--online/--offline",
        help="--online lets the configured provider write the summary; default: .env setting.",
    ),
) -> None:
    """Export the evaluation memo (.docx) for a tender: no ranking, no recommendation."""
    from tenderlens.core.steps.memo import export_memo, generate_memo

    settings = get_settings()
    if online is not None:
        settings = settings.model_copy(update={"offline": not online})
    try:
        engine = make_engine(settings)
        init_db(engine)
        with session_scope(engine) as session:
            result = generate_memo(session, settings, tender_id)
            target = out or settings.data_dir / f"memo_{tender_id}.docx"
            path = export_memo(session, settings, result.memo, target)
    except (DataError, FatalError) as exc:
        _fail(exc)
    memo = result.memo
    typer.echo(
        f"memo for run {memo.run_id}: {len(memo.compliance)} bids, {len(memo.risks)} risks, "
        f"{len(memo.review_items)} items need review; summary by {memo.summary_source.lower()}"
    )
    for note in memo.guard_notes:
        typer.echo(f"  guard: {note}")
    typer.echo(f"written: {path}")


@app.command()
def demo(
    online: bool | None = typer.Option(
        None, "--online/--offline",
        help="Default: offline (rule-based stand-in, no network). --online uses the .env provider.",
    ),
    data: Path = typer.Option(Path("data/synthetic"), "--data", help="Synthetic dataset folder."),
) -> None:
    """Set up the 3-bid demo tender (A clean, B appendix ICV, C Arabic scan) and evaluate it."""
    from tenderlens.core.pipeline import run_evaluation

    sys.path.insert(0, str(Path.cwd()))  # `evals/` lives at the repository root
    try:
        from evals.generate import DEFAULT_SEED, generate
        from evals.synth.plan import DEMO_SET
    except ModuleNotFoundError as exc:
        typer.echo(f"error: run this from the repository root ({exc})", err=True)
        raise typer.Exit(code=2) from exc

    settings = get_settings().model_copy(update={"offline": online is not True})
    files = {"A": "bid_01", "B": "bid_02", "C": "bid_03"}
    present = (data / "rfp.pdf").exists() and all(
        (data / "bids" / f"{b}.pdf").exists() for b in files.values()
    )
    if not present:
        typer.echo(f"generating the demo documents into {data} (fixed seed, about a minute)...")
        generate(data, DEFAULT_SEED, only=set(DEMO_SET.values()))
    try:
        engine = make_engine(settings)
        init_db(engine)
        with session_scope(engine) as session:
            tender = repo.create_tender(session, "TenderLens demo")
            ingest_document(
                session, settings, tender.id, DocumentRole.RFP,
                (data / "rfp.pdf").read_bytes(), "rfp.pdf",
            )
            for name, bid in files.items():
                typer.echo(f"reading bid {name} ({bid}.pdf)...")
                ingest_document(
                    session, settings, tender.id, DocumentRole.BID,
                    (data / "bids" / f"{bid}.pdf").read_bytes(), f"{bid}.pdf", name,
                )
        typer.echo("evaluating...")
        with session_scope(engine) as session:
            summary = run_evaluation(session, settings, tender.id)
    except (DataError, FatalError) as exc:
        _fail(exc)
    for outcome in summary.outcomes:
        typer.echo(
            f"  bid {outcome.bid_id}: {outcome.status}, {outcome.needs_review} item(s) need review"
        )
    typer.echo(f"tender: {tender.id}")
    typer.echo(f"next: `make ui` and pick this tender, or `uv run tenderlens report {tender.id}`")


@app.command("eval")
def eval_(
    groups: str = typer.Option(
        "", "--groups", help="Comma-separated tender groups (default: batch_1..batch_8)."
    ),
    online: bool | None = typer.Option(
        None, "--online/--offline",
        help="--online sends tokenised synthetic text to the provider; default: .env setting.",
    ),
    use_cache: bool = typer.Option(False, "--use-cache", help="Reuse cached model answers."),
    batch: bool = typer.Option(False, "--batch", help="4 model calls per bid instead of 13."),
    data: Path = typer.Option(Path("data/synthetic"), "--data", help="Synthetic dataset folder."),
    out_dir: Path = typer.Option(Path("evals/reports"), "--out-dir", help="Report folder."),
) -> None:
    """Run the evaluation harness; exits non-zero if a gated metric misses its threshold."""
    sys.path.insert(0, str(Path.cwd()))  # `evals/` lives at the repository root
    try:
        from evals.run import evaluate, write_reports
    except ModuleNotFoundError as exc:
        typer.echo(f"error: run this from the repository root ({exc})", err=True)
        raise typer.Exit(code=2) from exc

    settings = get_settings()
    if online is not None:
        settings = settings.model_copy(update={"offline": not online})
    if batch:
        settings = settings.model_copy(update={"batch_judgments": True})
    names = [g.strip() for g in groups.split(",") if g.strip()] or None
    results, thresholds, meta = evaluate(settings, data, names, use_cache)
    path, passed = write_reports(results, thresholds, meta, out_dir)
    typer.echo(f"report: {path}")
    for name, metric in results.metrics.items():
        typer.echo(f"  {name}: {'n/a' if metric.value is None else f'{metric.value:g}'}")
    typer.echo(f"gate: {'PASS' if passed else 'FAIL'}")
    if not passed:
        raise typer.Exit(code=1)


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

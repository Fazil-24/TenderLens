"""The 3-bid demo tender (A clean, B appendix ICV, C Arabic scan), shared by the CLI and the UI.

The documents come from the synthetic generator in `evals/`, which lives at the repository root and
is not part of the installed package, so this module needs to run from a checkout.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from sqlmodel import Session

from tenderlens.config import Settings
from tenderlens.core.errors import FatalError
from tenderlens.core.models import DocumentRole
from tenderlens.core.steps.intake import ingest_document
from tenderlens.store import repo

TENDER_NAME = "TenderLens demo"
BIDS = {"A": "bid_01", "B": "bid_02", "C": "bid_03"}

Say = Callable[[str], None]


def ensure_documents(data: Path, say: Say) -> None:
    """Write the demo documents into ``data`` unless they are already there (fixed seed)."""
    needed = [data / "rfp.pdf", *(data / "bids" / f"{b}.pdf" for b in BIDS.values())]
    if all(path.exists() for path in needed):
        return
    try:
        from evals.generate import DEFAULT_SEED, generate
        from evals.synth.plan import DEMO_SET
    except ModuleNotFoundError as exc:
        raise FatalError(f"run this from the repository root ({exc})") from exc
    say(f"generating the demo documents into {data} (fixed seed, about a minute)...")
    generate(data, DEFAULT_SEED, only=set(DEMO_SET.values()))


def create_tender(session: Session, settings: Settings, data: Path, say: Say) -> str:
    """Create the demo tender and read its RFP and three bids. Returns the tender id."""
    ensure_documents(data, say)
    tender = repo.create_tender(session, TENDER_NAME)
    ingest_document(
        session, settings, tender.id, DocumentRole.RFP, (data / "rfp.pdf").read_bytes(), "rfp.pdf"
    )
    for name, bid in BIDS.items():
        say(f"reading bid {name} ({bid}.pdf)...")
        ingest_document(
            session, settings, tender.id, DocumentRole.BID,
            (data / "bids" / f"{bid}.pdf").read_bytes(), f"{bid}.pdf", name,
        )
    return tender.id

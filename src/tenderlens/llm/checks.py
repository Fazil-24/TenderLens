"""`tenderlens llm check`: intake a bid, tokenise the licence page, ask the LLM stack about it."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from tenderlens.config import Settings
from tenderlens.core.errors import DataError
from tenderlens.core.models import DocumentRole
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.intake import extract_document
from tenderlens.llm.cache import ResponseCache
from tenderlens.llm.healthcheck import LicenceCheck, quote_is_on_page
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.providers import ProviderChain, build_providers
from tenderlens.llm.runner import LlmRunner, SessionRecorder
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit


def _is_licence_page(text: str) -> bool:
    folded = normalise(text).lower()
    return "tl-" in folded and ("licence" in folded or "الرخصه" in folded)


def run_licence_check(settings: Settings, pdf: Path) -> str:
    """Return a printable report. Uses a throwaway in-memory database."""
    document, _ = extract_document(
        pdf.read_bytes(), pdf.name, DocumentRole.BID, "tnd_check", pdf.stem, settings
    )
    page = next((p for p in document.pages if _is_licence_page(p.text)), None)
    if page is None:
        raise DataError(f"{pdf.name}: no trade licence page found")

    # StaticPool keeps one in-memory database across the connections the session opens.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        vault = PiiVault(session, "tnd_check", settings)
        tokenised = vault.tokenise(page.text)
        runner = LlmRunner(
            settings,
            ProviderChain(build_providers(settings), settings),
            recorder=SessionRecorder(session, "tnd_check", "run_check"),
            cache=ResponseCache(session, "tnd_check"),
            pii_guard=vault.leaks,
            tender_id="tnd_check",
            run_id="run_check",
        )
        result = runner.run(
            load_prompt("licence_check"),
            LicenceCheck,
            step="licence_check",
            trusted={"page_number": str(page.number)},
            untrusted={"page_text": tokenised},
            validators=[quote_is_on_page(tokenised)],
            bid_id=pdf.stem,
        )
        events = len(audit.list_events(session, "tnd_check"))
        chain_ok = audit.verify_chain(session, "tnd_check").ok
    lines = [
        f"status      : {result.status.value}",
        f"served by   : {result.provider} / {result.model_id}",
        f"calls       : {result.calls} (repairs {result.repairs}, retries {result.retries}, "
        f"fallbacks {result.fallbacks})",
        f"tokens      : {result.input_tokens} in / {result.output_tokens} out",
        f"latency     : {result.latency_s:.2f}s",
        f"audit       : {events} events, chain {'intact' if chain_ok else 'BROKEN'}",
    ]
    if result.value is not None:
        lines.append(f"answer      : {result.value.model_dump_json()}")
    lines += [f"error       : {e}" for e in result.errors]
    return "\n".join(lines)

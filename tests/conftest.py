from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from evals.generate import DEFAULT_SEED, generate
from evals.synth.plan import DEMO_SET
from sqlalchemy import Engine

from tenderlens.config import Settings, get_settings
from tenderlens.core.models import Document, DocumentRole
from tenderlens.core.steps.intake import IntakeStats, extract_document, ingest_document
from tenderlens.store.db import init_db, make_engine


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "var", offline=True)


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    eng = make_engine(settings)
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the CLI at an isolated data directory."""
    data_dir = tmp_path / "cli_var"
    monkeypatch.setenv("TENDERLENS_DATA_DIR", str(data_dir))
    monkeypatch.delenv("TENDERLENS_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    yield data_dir
    get_settings.cache_clear()


# ---- synthetic dataset: always produced by evals/generate.py, never hand-written ----
@pytest.fixture(scope="session")
def synthetic_full(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """All 40 bids + RFP (about a minute; shared by the whole session)."""
    out = tmp_path_factory.mktemp("synthetic_full")
    generate(out, DEFAULT_SEED)
    return out


@pytest.fixture(scope="session")
def synthetic_demo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """RFP + the 3-bid demo set only (ground truth is always the full truth)."""
    out = tmp_path_factory.mktemp("synthetic_demo")
    generate(out, DEFAULT_SEED, only=set(DEMO_SET.values()))
    return out


@pytest.fixture(scope="session")
def truth(synthetic_full: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (synthetic_full / "ground_truth.json").read_text(encoding="utf-8")
    )
    return data


def _extract_many(
    root: Path, truth: dict[str, Any], bid_ids: list[str]
) -> dict[str, tuple[Document, IntakeStats]]:
    settings = Settings()
    return {
        bid_id: extract_document(
            (root / truth["bids"][bid_id]["file"]).read_bytes(), f"{bid_id}.pdf",
            DocumentRole.BID, "tnd_fixture", bid_id, settings,
        )
        for bid_id in bid_ids
    }


@pytest.fixture(scope="session")
def digital_extractions(
    synthetic_full: Path, truth: dict[str, Any]
) -> dict[str, tuple[Document, IntakeStats]]:
    """Intake output for every digital (text-layer) bid, computed once per test session."""
    digital = [b for b, v in truth["bids"].items() if not v["scanned"]]
    return _extract_many(synthetic_full, truth, digital)


@pytest.fixture(scope="session")
def scanned_extractions(
    synthetic_full: Path, truth: dict[str, Any]
) -> dict[str, tuple[Document, IntakeStats]]:
    """Real-OCR intake output for three scans: demo bid C (Arabic), an English scan with a
    visible injection, and an Arabic scan with a visible injection. About two minutes."""
    return _extract_many(synthetic_full, truth, ["bid_03", "bid_24", "bid_39"])


# ---- an evaluated tender (offline run on three digital bids), copied per test ----
EVALUATED_BIDS = ("bid_01", "bid_05", "bid_32")  # clean, expired licence, vague commitment


class Evaluated:
    """A private copy of the evaluated tender: settings, engine and tender id."""

    def __init__(self, settings: Settings, engine: Engine, tender_id: str) -> None:
        self.settings, self.engine, self.tender = settings, engine, tender_id


@pytest.fixture(scope="session")
def evaluated_template(
    tmp_path_factory: pytest.TempPathFactory, synthetic_full: Path, truth: dict[str, Any]
) -> tuple[Path, str]:
    from tenderlens.core.pipeline import run_evaluation
    from tenderlens.store import repo
    from tenderlens.store.db import session_scope

    data_dir = tmp_path_factory.mktemp("evaluated_template")
    settings = Settings(offline=True, data_dir=data_dir)
    engine = make_engine(settings)
    init_db(engine)
    with session_scope(engine) as session:
        tender = repo.create_tender(session, "Evaluated tender")
        tender_id = tender.id
        ingest_document(
            session, settings, tender_id, DocumentRole.RFP,
            (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf",
        )
        for bid in EVALUATED_BIDS:
            ingest_document(
                session, settings, tender_id, DocumentRole.BID,
                (synthetic_full / truth["bids"][bid]["file"]).read_bytes(), f"{bid}.pdf", bid,
            )
    with session_scope(engine) as session:
        run_evaluation(session, settings, tender_id)
    engine.dispose()
    return data_dir, tender_id


@pytest.fixture
def evaluated(evaluated_template: tuple[Path, str], tmp_path: Path) -> Iterator[Evaluated]:
    import shutil

    template, tender_id = evaluated_template
    data_dir = tmp_path / "evaluated"
    shutil.copytree(template, data_dir)
    settings = Settings(offline=True, data_dir=data_dir)
    engine = make_engine(settings)
    yield Evaluated(settings, engine, tender_id)
    engine.dispose()

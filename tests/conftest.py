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
from tenderlens.core.steps.intake import IntakeStats, extract_document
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

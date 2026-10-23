from __future__ import annotations

from pathlib import Path

import pytest

from tenderlens.config import Settings
from tenderlens.core.errors import (
    DataError,
    FatalError,
    ProviderError,
    TenderLensError,
    TransientError,
    ValidationFailure,
)


def test_error_taxonomy_shares_base_and_keeps_context() -> None:
    for cls in (TransientError, ProviderError, ValidationFailure, DataError, FatalError):
        assert issubclass(cls, TenderLensError)
    err = DataError("corrupt pdf", filename="a.pdf")
    assert err.message == "corrupt pdf"
    assert err.context == {"filename": "a.pdf"}


def test_validation_failure_carries_repair_messages() -> None:
    assert ValidationFailure("bad").errors == ["bad"]
    failure = ValidationFailure("bad", errors=["w != 100", "no quote"])
    assert failure.errors == ["w != 100", "no quote"]


def test_settings_env_override_and_db_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TENDERLENS_MAX_PAGES", "12")
    monkeypatch.setenv("TENDERLENS_PROVIDER_CHAIN", '["ollama"]')
    monkeypatch.setenv("TENDERLENS_DATA_DIR", str(tmp_path))
    s = Settings()
    assert s.max_pages == 12
    assert s.provider_chain == ["ollama"]
    assert s.db_url.startswith("sqlite:///") and s.db_url.endswith("tenderlens.db")
    assert s.snapshot()["max_pages"] == 12


def test_explicit_database_url_wins() -> None:
    assert Settings(database_url="postgresql://x/y").db_url == "postgresql://x/y"

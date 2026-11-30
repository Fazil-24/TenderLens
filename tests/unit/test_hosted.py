"""The hosted deployment: the passcode gate, the hosted entry point and the demo-tender button."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from tenderlens import demo
from tenderlens.config import get_settings
from tenderlens.store import repo

ROOT = Path(__file__).resolve().parents[2]
APP = str(ROOT / "src" / "tenderlens" / "ui" / "app.py")
HOSTED = str(ROOT / "streamlit_app.py")
CODE = "test-passcode-only"


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # explicit empty values win over a developer's local .env
    monkeypatch.setenv("TENDERLENS_DATA_DIR", str(tmp_path / "var"))
    monkeypatch.setenv("TENDERLENS_OFFLINE", "1")
    monkeypatch.setenv("TENDERLENS_UI_PASSCODE", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.delenv("TENDERLENS_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _start(script: str = APP) -> AppTest:
    at = AppTest.from_file(script, default_timeout=120)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_without_a_passcode_the_app_opens_directly() -> None:
    assert _start().sidebar.radio


def test_nothing_is_shown_until_the_passcode_is_right(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENDERLENS_UI_PASSCODE", CODE)
    get_settings.cache_clear()
    at = _start()
    assert not at.sidebar.radio and not at.sidebar.selectbox

    at.text_input(key="passcode").set_value("not-it")
    at.button[0].click().run()
    assert any("Wrong passcode" in e.value for e in at.error)
    assert not at.sidebar.radio

    at.text_input(key="passcode").set_value(CODE)
    at.button[0].click().run()
    assert not at.exception
    assert at.sidebar.radio


def test_the_hosted_entry_refuses_a_key_without_a_passcode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    get_settings.cache_clear()
    at = _start(HOSTED)
    assert any("without a passcode" in e.value for e in at.error)
    assert not at.sidebar.radio and not at.text_input


def test_the_hosted_entry_serves_the_app_behind_the_passcode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setenv("TENDERLENS_UI_PASSCODE", CODE)
    get_settings.cache_clear()
    at = _start(HOSTED)
    assert at.text_input(key="passcode") and not at.sidebar.radio


def test_the_demo_button_creates_the_tender_in_the_data_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Path] = []

    def fake(session: Any, settings: Any, data: Path, say: Any) -> str:
        seen.append(data)
        return repo.create_tender(session, demo.TENDER_NAME).id

    # reading the three bids is covered by the `tenderlens demo` integration test
    monkeypatch.setattr(demo, "create_tender", fake)
    at = _start()
    at.button(key="load_demo").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert seen == [get_settings().data_dir / "synthetic"]
    assert any(demo.TENDER_NAME in option for option in at.sidebar.selectbox[0].options)

"""The Streamlit UI driven headlessly (streamlit.testing): the officer's click path, page by page.

File upload widgets cannot be driven by this harness; ingestion is covered through the API tests
and the evaluated-tender fixture, which uses the same service functions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session
from streamlit.testing.v1 import AppTest
from tests.conftest import Evaluated

from tenderlens.config import get_settings
from tenderlens.core.models import FindingStatus
from tenderlens.core.service import DISMISSED
from tenderlens.store import repo

APP = str(Path(__file__).resolve().parents[2] / "src" / "tenderlens" / "ui" / "app.py")
PAGES = (
    "Upload", "Criteria", "Review queue", "Compliance matrix", "Scores", "Risks", "Memo",
    "Run health",
)


@pytest.fixture
def app(evaluated: Evaluated, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setenv("TENDERLENS_DATA_DIR", str(evaluated.settings.data_dir))
    monkeypatch.setenv("TENDERLENS_OFFLINE", "1")
    monkeypatch.delenv("TENDERLENS_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    at = AppTest.from_file(APP, default_timeout=120)
    at.run()
    yield at
    get_settings.cache_clear()


def _open(at: AppTest, page: str, officer: str = "officer.one") -> AppTest:
    at.text_input(key="officer").set_value(officer)
    at.sidebar.radio[0].set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def _item(world: Evaluated, item_id: str) -> Any:
    with Session(world.engine) as session:
        found = repo.get_item(session, item_id)
    assert found is not None
    return found[1]


def _button(at: AppTest, prefix: str) -> Any:
    return next(b for b in at.button if str(b.key).startswith(prefix))


def test_the_committee_notice_is_on_every_page(app: AppTest) -> None:
    for page in PAGES:
        _open(app, page)
        assert any("never ranks bids" in i.value for i in app.info), page


def test_the_matrix_lists_bids_by_id_and_shows_a_citation_with_the_quote_highlighted(
    app: AppTest,
) -> None:
    _open(app, "Compliance matrix")
    table = next(m.value for m in app.markdown if "<table" in m.value)
    assert table.index("bid_01") < table.index("bid_05") < table.index("bid_32")
    assert ("PASS" in table and "NOT_FOUND" in table) or "FAIL" in table
    app.selectbox[0].set_value("bid_05").run()
    app.selectbox[1].set_value("M1").run()
    assert any("<mark>" in m.value for m in app.markdown)  # the cited line is highlighted


def test_approving_from_the_queue_is_recorded(app: AppTest, evaluated: Evaluated) -> None:
    _open(app, "Review queue")
    button = _button(app, "approve_")
    item_id = str(button.key).removeprefix("approve_")
    assert _item(evaluated, item_id).status is FindingStatus.NEEDS_REVIEW
    button.click().run()
    assert not app.exception
    assert _item(evaluated, item_id).status is FindingStatus.APPROVED


def test_approving_without_a_name_is_refused(app: AppTest, evaluated: Evaluated) -> None:
    _open(app, "Review queue", officer="")
    button = _button(app, "approve_")
    item_id = str(button.key).removeprefix("approve_")
    button.click().run()
    assert any("Enter your name" in w.value for w in app.warning)
    assert _item(evaluated, item_id).status is FindingStatus.NEEDS_REVIEW


def test_an_override_needs_a_reason_and_is_then_stored(app: AppTest, evaluated: Evaluated) -> None:
    _open(app, "Review queue")
    save = next(
        b for b in app.button
        if str(b.key).startswith("override_") and _item(evaluated, str(b.key)[9:]).__class__.__name__ == "RiskFlag"
    )
    item_id = str(save.key).removeprefix("override_")
    save.click().run()
    assert any("requires a reason" in e.value for e in app.error)
    assert _item(evaluated, item_id).status is FindingStatus.NEEDS_REVIEW

    app.text_area(key=f"reason_{item_id}").set_value("This is how the bid is meant to read.")
    _button(app, f"override_{item_id}").click().run()
    assert not app.exception
    assert _item(evaluated, item_id).status is FindingStatus.OVERRIDDEN
    with Session(evaluated.engine) as session:
        (override,) = repo.list_overrides(session, evaluated.tender)
    assert override.new_value == DISMISSED and override.reason.startswith("This is how")


def test_scores_show_totals_that_are_not_an_ordering(app: AppTest) -> None:
    _open(app, "Scores")
    assert any("not used to order the bids" in c.value for c in app.caption)
    rows = app.dataframe[0].value
    assert list(rows["bid"]) == ["bid_01", "bid_05", "bid_32"]


def test_criteria_page_shows_the_versioned_checklist(app: AppTest) -> None:
    _open(app, "Criteria")
    assert any("Version 1" in c.value for c in app.caption)
    assert any("Weights add up to 100" in s.value for s in app.success)


def test_risks_are_grouped_by_bid_with_their_source(app: AppTest) -> None:
    _open(app, "Risks")
    headings = [h.value for h in app.markdown if h.value.startswith("#### ")]
    assert headings == ["#### bid_05", "#### bid_32"]  # bid_01 has no risks
    labels = [e.label for e in app.expander]
    assert any("EXPIRED_DOCUMENT" in x and "RULE" in x for x in labels)
    assert any("VAGUE_COMMITMENT" in x and "LLM" in x for x in labels)


def test_the_memo_is_generated_previewed_and_exportable(app: AppTest) -> None:
    _open(app, "Memo")
    app.button[0].click().run()
    assert not app.exception
    assert app.session_state["memo_bytes"][:2] == b"PK"  # a .docx is a zip file
    assert any("Evaluation memo" in t.value for t in app.text)
    assert any(a.label == "Download .docx" for a in app.get("download_button"))


def test_run_health_shows_the_run_and_the_audit_chain(app: AppTest) -> None:
    _open(app, "Run health")
    assert any("chain intact" in s.value for s in app.success)
    assert any("offline:offline" in c.value for c in app.caption)
    assert app.metric

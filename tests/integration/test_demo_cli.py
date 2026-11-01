"""`tenderlens demo`: the one-command setup of the 3-bid demo tender (offline, no network)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tenderlens.cli import app
from tenderlens.config import get_settings
from tenderlens.store import repo
from tenderlens.store.db import make_engine, session_scope


def test_demo_sets_up_and_evaluates_the_three_bids(
    synthetic_demo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_settings.cache_clear()
    tessdata = get_settings().resolved_tessdata_dir  # bid C is a scan
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    monkeypatch.setenv("TENDERLENS_DATA_DIR", str(tmp_path / "var"))
    if tessdata is not None:
        monkeypatch.setenv("TENDERLENS_TESSDATA_DIR", str(tessdata))
    get_settings.cache_clear()
    out = CliRunner().invoke(app, ["demo", "--data", str(synthetic_demo)])
    settings = get_settings()
    get_settings.cache_clear()
    assert out.exit_code == 0, out.output
    for bid in "ABC":
        assert f"bid {bid}:" in out.output
    tender_id = next(ln.split(": ", 1)[1] for ln in out.output.splitlines() if ln.startswith("tender: "))
    engine = make_engine(settings)
    with session_scope(engine) as session:
        assert repo.get_tender(session, tender_id) is not None
        assert {f.bid_id for f in repo.list_compliance(session, tender_id)} == {"A", "B", "C"}
        assert len(repo.list_runs(session, tender_id)) == 1
    engine.dispose()

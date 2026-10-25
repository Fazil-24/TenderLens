from __future__ import annotations

import io
import json
import sys

import pytest

from tenderlens.obs.logging import configure_logging, get_logger


def test_logging_survives_a_closed_stderr_and_follows_the_current_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLI runner closes the stderr it swapped in; later log calls must neither raise nor go
    to the dead stream."""
    first = io.StringIO()
    monkeypatch.setattr(sys, "stderr", first)
    configure_logging("INFO")
    first.close()
    get_logger("tenderlens.test").info("after_close")  # must not raise

    second = io.StringIO()
    monkeypatch.setattr(sys, "stderr", second)
    get_logger("tenderlens.test").info("now_visible", page=3)
    line = json.loads(second.getvalue().strip().splitlines()[-1])
    assert line["event"] == "now_visible" and line["page"] == 3

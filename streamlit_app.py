"""Entry point for the hosted UI (Streamlit Community Cloud); see docs/DEPLOY.md.

Locally, use `src/tenderlens/ui/app.py` (`make ui`). This file adds what a host needs: the package
paths (without installing the project), the host's secrets as environment variables, and a refusal
to serve a model key to anyone who has the link.
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
for entry in (str(ROOT), str(ROOT / "src")):
    if entry not in sys.path:
        sys.path.insert(0, entry)


def _export_secrets() -> None:
    """Root-level host secrets become environment variables, which `Settings` reads."""
    try:
        items = list(st.secrets.items())
    except FileNotFoundError:  # no secrets configured: offline defaults apply
        return
    for name, value in items:
        if isinstance(value, str | int | float):
            os.environ[name] = str(value)


_export_secrets()

from tenderlens.config import get_settings  # noqa: E402  (needs the paths and secrets above)

settings = get_settings()
if (settings.google_api_key or settings.openai_api_key) and settings.ui_passcode is None:
    st.error(
        "A model API key is configured without a passcode, so this app will not start. "
        "Add TENDERLENS_UI_PASSCODE to the app's secrets."
    )
    st.stop()

runpy.run_path(str(ROOT / "src" / "tenderlens" / "ui" / "app.py"), run_name="__main__")

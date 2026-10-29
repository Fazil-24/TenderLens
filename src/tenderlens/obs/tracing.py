"""Optional Langfuse tracing (spec §10), enabled by ``TENDERLENS_LANGFUSE_ENABLED=1``.

Traces carry the prompts the LLM actually received, which are tokenised (PII is replaced before
any call), so no raw personal data reaches Langfuse either.
"""

from __future__ import annotations

import os
from typing import Any

from tenderlens.config import Settings
from tenderlens.core.errors import FatalError


def tracing_enabled(settings: Settings) -> bool:
    return settings.langfuse_enabled


def callbacks(settings: Settings) -> list[Any]:
    """LangChain callback handlers for this run: empty unless Langfuse is switched on."""
    if not settings.langfuse_enabled:
        return []
    try:
        from langfuse.langchain import CallbackHandler
    except ImportError as exc:
        raise FatalError(
            "TENDERLENS_LANGFUSE_ENABLED=1 but langfuse is not installed "
            "(install it with `uv sync --extra langfuse`)"
        ) from exc
    for name in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        if not os.environ.get(name):
            raise FatalError(f"Langfuse tracing needs {name} in the environment")
    return [CallbackHandler()]

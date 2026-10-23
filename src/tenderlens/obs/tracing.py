"""Optional Langfuse tracing (spec §10). Wired up in phase 4 with the LLM layer."""

from __future__ import annotations

from tenderlens.config import Settings


def tracing_enabled(settings: Settings) -> bool:
    return settings.langfuse_enabled

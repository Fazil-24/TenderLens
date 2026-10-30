"""Response cache (spec §8.4): reuse a valid answer when nothing it depends on has changed.

The key is ``(prompt_id, prompt_version, model_id, sha256(input))``. Only answers that passed
validation are stored, so a cached answer is always a good one. The cache holds tokenised
content only (the LLM never sees PII), and rows remember their tender so a purge removes them.
"""

from __future__ import annotations

import hashlib
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

from tenderlens.store.db import LlmCacheRow


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_key(prompt_id: str, prompt_version: int, model_id: str, input_hash: str) -> str:
    return sha256_text(f"{prompt_id}|{prompt_version}|{model_id}|{input_hash}")


@dataclass(frozen=True)
class CachedAnswer:
    output: str
    provider: str
    model_id: str
    input_tokens: int
    output_tokens: int


class ResponseCache:
    """Cache backed by the caller's session; pass a lock to share it between threads."""

    def __init__(
        self, session: Session, tender_id: str, lock: AbstractContextManager[Any] | None = None
    ) -> None:
        self._session = session
        self._tender_id = tender_id
        self._lock: AbstractContextManager[Any] = lock or nullcontext()

    def get(self, key: str) -> CachedAnswer | None:
        with self._lock:
            return self._get(key)

    def _get(self, key: str) -> CachedAnswer | None:
        row = self._session.get(LlmCacheRow, key)
        if row is None:
            return None
        return CachedAnswer(
            row.output, row.provider, row.model_id, row.input_tokens, row.output_tokens
        )

    def put(
        self,
        key: str,
        *,
        prompt_id: str,
        prompt_version: int,
        model_id: str,
        input_hash: str,
        output: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        with self._lock:
            self._put(
                key, prompt_id, prompt_version, model_id, input_hash, output, provider,
                input_tokens, output_tokens,
            )

    def _put(
        self,
        key: str,
        prompt_id: str,
        prompt_version: int,
        model_id: str,
        input_hash: str,
        output: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        row = self._session.get(LlmCacheRow, key)
        if row is None:
            row = LlmCacheRow(
                key=key, tender_id=self._tender_id, prompt_id=prompt_id,
                prompt_version=prompt_version, model_id=model_id, input_hash=input_hash,
                output=output, provider=provider, input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        else:
            row.output, row.provider = output, provider
            row.input_tokens, row.output_tokens = input_tokens, output_tokens
        self._session.add(row)
        self._session.flush()

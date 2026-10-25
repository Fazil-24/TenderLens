"""Reversible pseudonymisation (spec §6.3). Local only; scoped to one tender.

The LLM only ever sees tokens such as ``<PERSON_3>``. The same person or number always gets the
same token within a tender. Tokens are turned back into values only for display (the UI).
Company names, prices and technical content are not PII and are left alone (DECISIONS.md).
"""

from __future__ import annotations

import re
from collections import Counter

from sqlmodel import Session, col, select

from tenderlens.config import Settings
from tenderlens.core.models import Document, Page, Section
from tenderlens.core.normalise import normalise
from tenderlens.obs.logging import get_logger
from tenderlens.pii.detector import ENTITY_TYPES, PiiDetector
from tenderlens.store import audit
from tenderlens.store.db import PiiVaultRow

log = get_logger("tenderlens.pii")

_TOKEN = re.compile(rf"<({'|'.join(ENTITY_TYPES)})_(\d+)>")
_DIGIT_TYPES = {"PHONE", "EMIRATES_ID"}
_MIN_DIGIT_KEY = 8  # shorter keys would produce accidental matches in the leak check


def canonical_key(entity_type: str, value: str) -> str:
    """Normalised identity of a value, so formatting variants share one token."""
    if entity_type == "PHONE":
        digits = re.sub(r"\D", "", value)
        if digits.startswith("00"):
            digits = digits[2:]
        if digits.startswith("0") and len(digits) == 10:
            digits = "971" + digits[1:]
        return digits
    if entity_type == "EMIRATES_ID":
        return re.sub(r"\D", "", value)
    if entity_type == "IBAN":
        return re.sub(r"\s+", "", value).upper()
    if entity_type == "PASSPORT":
        return value.strip().upper()
    if entity_type == "EMAIL":
        return value.strip().lower()
    return normalise(value).casefold().replace("-", " ")


def _defuse(text: str) -> str:
    """Stop a document from containing a ready-made token: it could be re-hydrated in the UI."""
    return _TOKEN.sub(lambda m: "‹" + m.group(0)[1:-1] + "›", text)


class PiiVault:
    def __init__(self, session: Session, tender_id: str, settings: Settings) -> None:
        self._session = session
        self._tender_id = tender_id
        self._detector = PiiDetector(settings)
        self._by_key: dict[tuple[str, str], str] = {}
        self._by_token: dict[str, PiiVaultRow] = {}
        self._counters: Counter[str] = Counter()
        rows = session.exec(
            select(PiiVaultRow)
            .where(PiiVaultRow.tender_id == tender_id)
            .order_by(col(PiiVaultRow.id))
        )
        for row in rows:
            self._remember(row)

    def _remember(self, row: PiiVaultRow) -> None:
        self._by_key[(row.entity_type, row.key)] = row.token
        self._by_token[row.token] = row
        index = int(row.token.rsplit("_", 1)[1].rstrip(">"))
        self._counters[row.entity_type] = max(self._counters[row.entity_type], index)

    def _token_for(self, entity_type: str, value: str) -> str:
        key = canonical_key(entity_type, value)
        existing = self._by_key.get((entity_type, key))
        if existing:
            return existing
        self._counters[entity_type] += 1
        token = f"<{entity_type}_{self._counters[entity_type]}>"
        row = PiiVaultRow(
            tender_id=self._tender_id, entity_type=entity_type, token=token, key=key, value=value
        )
        self._session.add(row)
        self._remember(row)
        return token

    # ------------------------------------------------------------------ tokenise
    def tokenise(self, text: str) -> str:
        text = _defuse(text)
        out = text
        for span in reversed(self._detector.detect(text)):  # right to left keeps offsets valid
            token = self._token_for(span.entity_type, span.text)
            out = out[: span.start] + token + out[span.end :]
        self._session.flush()
        return out

    def tokenise_document(self, doc: Document) -> Document:
        """A copy of the document with every page, section title and section text tokenised."""
        before = Counter(self._counters)
        pages = []
        for page in doc.pages:
            text = self.tokenise(page.text)
            pages.append(
                Page(
                    number=page.number, text=text, normalised_text=normalise(text),
                    source=page.source, ocr_confidence=page.ocr_confidence, flags=list(page.flags),
                )
            )
        sections = [
            Section(
                id=s.id, title=self.tokenise(s.title), start_page=s.start_page,
                end_page=s.end_page, text=self.tokenise(s.text),
            )
            for s in doc.sections
        ]
        new_tokens = {t: n - before[t] for t, n in self._counters.items() if n - before[t]}
        audit.append_event(
            self._session, self._tender_id, "pii_tokenised",
            {
                "document_id": doc.id,
                "new_tokens": new_tokens,
                "total": sum(self._counters.values()),
            },
        )
        log.info("pii_tokenised", document_id=doc.id, new_tokens=new_tokens)
        return doc.model_copy(update={"pages": pages, "sections": sections})

    # ------------------------------------------------------------------ rehydrate / check
    def rehydrate(self, text: str) -> str:
        """Display only (UI): replace known tokens with their values. Never send this to an LLM."""

        def swap(match: re.Match[str]) -> str:
            row = self._by_token.get(match.group(0))
            return row.value if row else match.group(0)

        return _TOKEN.sub(swap, text)

    def leaks(self, text: str) -> list[str]:
        """Tokens whose original value still appears in ``text`` (empty = nothing leaks)."""
        compact_digits = re.sub(r"\D", "", text)
        haystack = normalise(text).casefold().replace("-", " ")
        found = []
        for (entity_type, key), token in self._by_key.items():
            if entity_type in _DIGIT_TYPES:
                hit = len(key) >= _MIN_DIGIT_KEY and key in compact_digits
            elif entity_type in {"IBAN", "PASSPORT", "EMAIL"}:
                hit = key.lower() in re.sub(r"\s+", "", text).lower()
            else:
                hit = key in haystack
            if hit:
                found.append(token)
        return sorted(found)

    def entries(self) -> list[tuple[str, str, str]]:
        """(token, entity type, value) for every vault entry, for authorised display."""
        return [(r.token, r.entity_type, r.value) for r in self._by_token.values()]

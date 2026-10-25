"""PII detection: Presidio with built-in and custom UAE recognizers, per language chunk."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import spacy
from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
from presidio_analyzer.nlp_engine import NlpEngineProvider, SpacyNlpEngine
from presidio_analyzer.predefined_recognizers import EmailRecognizer, PhoneRecognizer

from tenderlens.config import Settings
from tenderlens.pii.recognizers import (
    EMIRATES_ID,
    PASSPORT,
    UAE_IBAN,
    UAE_PHONE,
    EmailPatternRecognizer,
    EmiratesIdRecognizer,
    FilteredSpacyRecognizer,
    GazetteerNameRecognizer,
    PassportRecognizer,
    UaeIbanRecognizer,
    UaePhoneRecognizer,
)

PERSON = "PERSON"
EMAIL = "EMAIL"
PHONE = "PHONE"
IBAN = "IBAN"
ENTITY_TYPES = (PERSON, EMAIL, PHONE, EMIRATES_ID, IBAN, PASSPORT)

_PRESIDIO_TO_OURS = {
    "PERSON": PERSON,
    "EMAIL_ADDRESS": EMAIL,
    "PHONE_NUMBER": PHONE,
    UAE_PHONE: PHONE,
    EMIRATES_ID: EMIRATES_ID,
    UAE_IBAN: IBAN,
    PASSPORT: PASSPORT,
}
_ARABIC = re.compile("[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_LETTER = re.compile(r"[^\W\d_]")


@dataclass(frozen=True)
class PiiSpan:
    start: int
    end: int
    entity_type: str
    text: str
    score: float


class _BlankNlpEngine(SpacyNlpEngine):
    """Tokenizer-only pipeline for languages without a model (Arabic): no NER, patterns only."""

    def __init__(self, lang: str) -> None:
        super().__init__(models=[{"lang_code": lang, "model_name": f"blank-{lang}"}])
        self._lang = lang

    def load(self) -> None:
        self.nlp = {self._lang: spacy.blank(self._lang)}  # type: ignore[assignment]


def _registry(lang: str) -> RecognizerRegistry:
    registry = RecognizerRegistry(supported_languages=[lang])
    recognizers = [
        EmailRecognizer(supported_language=lang),
        EmailPatternRecognizer(lang),
        PhoneRecognizer(supported_language=lang, supported_regions=("AE",)),
        EmiratesIdRecognizer(lang),
        UaePhoneRecognizer(lang),
        UaeIbanRecognizer(lang),
        PassportRecognizer(lang),
        GazetteerNameRecognizer(lang),
    ]
    if lang == "en":
        recognizers.append(FilteredSpacyRecognizer(supported_language="en"))
    for recognizer in recognizers:
        registry.add_recognizer(recognizer)
    return registry


@lru_cache(maxsize=2)
def _engines(spacy_model: str) -> dict[str, AnalyzerEngine]:
    """One analyzer per language; built once per process (loading the model is slow)."""
    english_nlp = NlpEngineProvider(
        nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": spacy_model}],
        }
    ).create_engine()
    return {
        "en": AnalyzerEngine(
            registry=_registry("en"), nlp_engine=english_nlp, supported_languages=["en"]
        ),
        "ar": AnalyzerEngine(
            registry=_registry("ar"), nlp_engine=_BlankNlpEngine("ar"), supported_languages=["ar"]
        ),
    }


def line_language(line: str, arabic_ratio: float) -> str:
    letters = _LETTER.findall(line)
    if not letters:
        return "en"
    arabic = sum(1 for ch in letters if _ARABIC.match(ch))
    return "ar" if arabic / len(letters) >= arabic_ratio else "en"


def resolve_overlaps(spans: list[PiiSpan]) -> list[PiiSpan]:
    """Keep the strongest span where several overlap (higher score, then longer)."""
    kept: list[PiiSpan] = []
    for span in sorted(spans, key=lambda s: (-s.score, -(s.end - s.start), s.start)):
        if all(span.end <= k.start or span.start >= k.end for k in kept):
            kept.append(span)
    return sorted(kept, key=lambda s: s.start)


def _chunks(text: str, arabic_ratio: float) -> list[tuple[int, str, str]]:
    """(offset, language, text): runs of consecutive lines in one language.

    Analysing consecutive lines together lets a name wrapped over two lines still be matched;
    the language split keeps English NER away from Arabic lines.
    """
    chunks: list[tuple[int, str, list[str]]] = []
    offset = 0
    for line in text.split("\n"):
        if _LETTER.search(line) or any(ch.isdigit() for ch in line):
            lang = line_language(line, arabic_ratio)
            if chunks and chunks[-1][1] == lang and chunks[-1][0] + len(
                "\n".join(chunks[-1][2])
            ) + 1 == offset:
                chunks[-1][2].append(line)
            else:
                chunks.append((offset, lang, [line]))
        offset += len(line) + 1
    return [(start, lang, "\n".join(lines)) for start, lang, lines in chunks]


class PiiDetector:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def detect(self, text: str) -> list[PiiSpan]:
        engines = _engines(self._settings.pii_spacy_model)
        entities = list(_PRESIDIO_TO_OURS)
        spans: list[PiiSpan] = []
        for offset, lang, chunk in _chunks(text, self._settings.pii_arabic_ratio):
            results: list[Any] = engines[lang].analyze(
                text=chunk,
                language=lang,
                entities=entities,
                score_threshold=self._settings.pii_min_score,
            )
            for r in results:
                raw = chunk[r.start : r.end]
                text_span = raw.strip()  # spaCy entities can carry a trailing newline
                if not text_span:
                    continue
                start = r.start + (len(raw) - len(raw.lstrip()))
                spans.append(
                    PiiSpan(
                        offset + start,
                        offset + start + len(text_span),
                        _PRESIDIO_TO_OURS[r.entity_type],
                        text_span,
                        float(r.score),
                    )
                )
        return resolve_overlaps(spans)

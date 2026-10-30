"""Section retrieval: BM25 over a bid's sections, in English and Arabic (spec §6.5).

No vector database: a bid has a few dozen sections. The query is the requirement text plus a
built-in procurement glossary that adds the Arabic terms for English words and vice versa, so an
English requirement finds an Arabic bid. Matching runs on normalised text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from rank_bm25 import BM25Plus

from tenderlens.core.models import Document, PageFlag, Section
from tenderlens.core.normalise import normalise

_WORD = re.compile(r"\w+", re.UNICODE)
_STOP = frozenset(
    ["the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "with", "by", "is", "are", "be", "as", "at", "that", "this", "must", "shall", "will", "from", "its", "it", "any", "all", "each"]
)

# English words and the Arabic words that mean the same in procurement documents.
_GLOSSARY: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("licence", "license", "licensed"), ("رخصة", "ترخيص")),
    (("trade", "commercial"), ("تجارية", "تجاري")),
    (("certificate", "certification", "certified"), ("شهادة", "شهادات", "مصدقة")),
    (("icv", "in-country", "country"), ("القيمة", "المضافة", "المحلية", "محلية")),
    (("bond", "guarantee", "bank"), ("كفالة", "ضمان", "بنكي", "البنك", "بنك")),
    (("bid", "tender", "proposal"), ("عرض", "مناقصة")),
    (("hosted", "hosting", "host", "data", "centre", "center"), ("استضافة", "تستضاف", "بيانات", "مركز")),
    (("uae", "emirates", "emirate"), ("الإمارات", "الإمارة")),
    (("price", "pricing", "cost", "prices", "dirhams", "aed"), ("سعر", "الأسعار", "أسعار", "درهم", "تكلفة")),
    (("schedule", "itemised"), ("جدول", "مفصل")),
    (("payment", "terms", "warranty", "service", "levels"), ("دفع", "الدفع", "شروط", "ضمان", "الخدمة")),
    (("team", "experience", "references", "personnel"), ("فريق", "خبرة", "مراجع", "الكوادر")),
    (("security", "protection", "encryption", "incident"), ("أمن", "الأمن", "حماية", "تشفير", "حادث")),
    (("implementation", "plan", "timeline", "milestones", "phases"), ("تنفيذ", "التنفيذ", "خطة", "معالم", "مراحل")),
    (("architecture", "solution", "platform", "artificial", "intelligence", "ai"), ("بنية", "حل", "منصة", "الذكاء", "الاصطناعي")),
    (("language", "arabic", "english", "dialects", "speech"), ("لغة", "اللغة", "العربية", "الإنجليزية", "اللهجات")),
    (("appendix", "annex", "supporting"), ("ملحق", "الملحق", "الداعمة")),
    (("expiry", "expires", "valid", "validity", "expired"), ("انتهاء", "سارية", "صلاحية", "ساري")),
    (("contact", "centre", "citizen"), ("اتصال", "المتعاملين")),
)


@lru_cache(maxsize=1)
def _glossary_map() -> dict[str, tuple[str, ...]]:
    mapping: dict[str, set[str]] = {}
    for english, arabic in _GLOSSARY:
        for word in english:
            mapping.setdefault(normalise(word), set()).update(normalise(a) for a in arabic)
        for word in arabic:
            mapping.setdefault(normalise(word), set()).update(normalise(e) for e in english)
    return {k: tuple(sorted(v)) for k, v in mapping.items()}


def _light_stem(token: str) -> str:
    """Drop the Arabic definite article, so "الرخصه" and "رخصه" are the same term."""
    return token[2:] if token.startswith("ال") and len(token) > 4 else token


def tokenise(text: str) -> list[str]:
    """Normalised word tokens without stop words and one-letter tokens."""
    words = _WORD.findall(normalise(text).lower())
    return [_light_stem(t) for t in words if len(t) > 1 and t not in _STOP]


def expand_query(text: str) -> list[str]:
    """Query tokens plus their glossary translations (English <-> Arabic)."""
    glossary = _glossary_map()
    tokens = tokenise(text)
    extra = [t for token in tokens for t in glossary.get(token, ())]
    return tokens + [t for e in extra for t in tokenise(e)]


@dataclass(frozen=True)
class Passage:
    """A retrieved part of a bid, with where it sits."""

    section_id: str
    title: str
    start_page: int
    end_page: int
    text: str
    flagged_injection: bool = False

    def label(self) -> str:
        pages = (
            f"Page {self.start_page}"
            if self.start_page == self.end_page
            else f"Pages {self.start_page}-{self.end_page}"
        )
        warning = " | WARNING: suspected prompt injection on this page" if self.flagged_injection else ""
        return f"[{pages} | Section: {self.title}{warning}]"


def _title_of(page_no: int, sections: list[Section]) -> tuple[str, str]:
    """(section id, title) of the last section that starts on or before the page."""
    chosen = sections[0]
    for section in sections:
        if section.start_page <= page_no:
            chosen = section
    return chosen.id, chosen.title


class SectionIndex:
    """BM25 index over a document, one passage per page labelled with its section title.

    Pages, not whole sections, are the unit so every passage has exactly one page number to
    cite. A section's title is added to each of its pages and counts double in the ranking.
    """

    def __init__(self, doc: Document) -> None:
        if not doc.pages:
            raise ValueError("document has no pages to index")
        self._passages = []
        for page in doc.pages:
            section_id, title = (
                _title_of(page.number, doc.sections) if doc.sections else ("", f"Page {page.number}")
            )
            self._passages.append(
                Passage(
                    section_id, title, page.number, page.number, page.text,
                    PageFlag.SUSPECTED_INJECTION in page.flags,
                )
            )
        corpus = [tokenise(f"{p.title} {p.title} {p.text}") for p in self._passages]
        self._bm25 = BM25Plus(corpus)

    @property
    def passages(self) -> list[Passage]:
        return list(self._passages)

    def search(self, query: str, k: int) -> list[Passage]:
        """The ``k`` best sections for the query, best first (sections with no overlap omitted)."""
        tokens = expand_query(query)
        if not tokens:
            return []
        scores = self._bm25.get_scores(tokens)
        ranked = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
        chosen = [i for i in ranked[:k] if scores[i] > 0]
        return [self._passages[i] for i in sorted(chosen, key=lambda i: self._passages[i].start_page)]


def format_passages(passages: list[Passage]) -> str:
    """Page-labelled text for a prompt (goes inside the untrusted data block)."""
    return "\n\n".join(f"{p.label()}\n{p.text}" for p in passages)

"""Award-language guard (spec §6.10): the system never ranks bids or recommends an award.

Any text the model writes for the memo or for a risk description is checked against these
patterns. A hit is a `ValidationFailure`-style message for the repair loop; if the model cannot
produce clean text, code writes the text instead. The patterns are deliberately broad: a false
alarm costs one repair, a missed recommendation costs the principle that the committee decides.
"""

from __future__ import annotations

import re

_PATTERNS: tuple[tuple[str, str], ...] = (
    ("recommendation", r"\brecommend\w*|\badvis(?:e|es|ed|ing)\s+(?:that|to)\b|\bwe suggest\b"),
    ("a winner", r"\bwinn(?:er|ers|ing)\b"),
    ("a selection", r"\bshould\s+(?:be\s+)?(?:awarded|selected|chosen|rejected|disqualified|excluded)\b"),
    ("an award decision", r"\baward(?:ed|ing|s)?\s+(?:the\s+|this\s+|a\s+)?(?:contract|tender|bid|work)\b"),
    ("a preferred bid", r"\b(?:best|strongest|top|preferred|leading|most\s+(?:suitable|competitive|"
     r"qualified|attractive)|highest[- ]rank\w*)\s+(?:bid|bids|bidder|bidders|proposal|offer|vendor|"
     r"supplier|option|candidate)\b"),
    ("a ranking", r"\brank(?:s|ed|ing|ings)?\b|\b(?:first|second|third|1st|2nd|3rd)\s+(?:place|rank|position)\b"
     r"|\bin\s+(?:first|second|third)\s+place\b|\bnumber\s+one\b|\bleaderboard\b"),
    ("a comparison of bids", r"\b(?:better|worse|stronger|weaker|superior|inferior)\s+than\s+(?:bid|the other)\b"),
    # Arabic
    ("توصية", r"نوصي|نوصى|ننصح|توصية|يوصى"),
    ("الفائز", r"الفائز|العرض الفائز|الأفضل|الأنسب|الأقوى عرض"),
    ("ترسية", r"ترسية العقد|يجب ترسية|ينبغي ترسية|يرسى العقد|ترسو المناقصة"),
    ("ترتيب", r"المرتبة الأولى|المركز الأول|الأعلى ترتيب|ترتيب العروض"),
)
_COMPILED = tuple((name, re.compile(rx, re.IGNORECASE)) for name, rx in _PATTERNS)


def award_language(text: str) -> list[str]:
    """The kinds of award language found in the text (empty = clean)."""
    return [name for name, rx in _COMPILED if rx.search(text)]


def award_language_errors(text: str, where: str = "the text") -> list[str]:
    """Repair messages for award language in ``text`` (empty = clean)."""
    hits = award_language(text)
    if not hits:
        return []
    return [
        f"{where} contains language about {', '.join(hits)}. This system never ranks bids or "
        "recommends an award; remove it and report only what the bid says or what was found"
    ]

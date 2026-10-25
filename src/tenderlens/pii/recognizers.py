"""Custom Presidio recognizers for UAE identifiers and names (spec §6.3)."""

from __future__ import annotations

import re

from presidio_analyzer import Pattern, PatternRecognizer, RecognizerResult
from presidio_analyzer.predefined_recognizers import SpacyRecognizer

from tenderlens.pii import names

EMIRATES_ID = "EMIRATES_ID"
UAE_PHONE = "UAE_PHONE"
UAE_IBAN = "UAE_IBAN"
PASSPORT = "PASSPORT"
ARABIC_NAME = "PERSON_NAME_GAZETTEER"


def luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_valid(iban: str) -> bool:
    compact = re.sub(r"\s+", "", iban).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", compact):
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


class EmiratesIdRecognizer(PatternRecognizer):
    """784-YYYY-NNNNNNN-C, with or without separators; the check digit is a Luhn digit."""

    def __init__(self, supported_language: str = "en") -> None:
        super().__init__(
            supported_entity=EMIRATES_ID,
            patterns=[
                Pattern("emirates_id", r"(?<!\d)784[-\s]?\d{4}[-\s]?\d{7}[-\s]?\d(?!\d)", 0.85)
            ],
            context=["emirates id", "eid", "الهوية الإماراتية", "هوية"],
            supported_language=supported_language,
        )

    def validate_result(self, pattern_text: str) -> bool | None:
        digits = re.sub(r"\D", "", pattern_text)
        return len(digits) == 15 and luhn_valid(digits)


class UaePhoneRecognizer(PatternRecognizer):
    """UAE mobile (5X) and landline (2,3,4,6,7,9) numbers in +971, 00971 and local 0 forms."""

    def __init__(self, supported_language: str = "en") -> None:
        sep = r"[\s-]?"
        international = r"(?<![\d+])(?:\+|00)971"  # may touch a letter: "Mobile+971..."
        local = r"(?<![\w+])0"
        mobile = rf"5[024568]{sep}\d{{3}}{sep}\d{{4}}"
        landline = rf"[234679]{sep}\d{{3}}{sep}\d{{4}}"
        patterns = [
            Pattern(name, rf"{prefix}{sep}(?:{body})(?!\d)", 0.8)
            for name, prefix, body in (
                ("intl_mobile", international, mobile),
                ("intl_landline", international, landline),
                ("local_mobile", local, mobile),
                ("local_landline", local, landline),
            )
        ]
        # OCR often reads "+971" as "4971" or drops the plus: one stray digit before "971".
        patterns.append(
            Pattern(
                "ocr_tolerant",
                rf"(?<!\d)\d?971{sep}(?:{mobile}|{landline})(?!\d)",
                0.6,
            )
        )
        super().__init__(
            supported_entity=UAE_PHONE, patterns=patterns, supported_language=supported_language
        )


class UaeIbanRecognizer(PatternRecognizer):
    """AE + 2 check digits + 19 digits (23 characters), spaces allowed; mod-97 validated."""

    def __init__(self, supported_language: str = "en") -> None:
        super().__init__(
            supported_entity=UAE_IBAN,
            patterns=[Pattern("uae_iban", r"(?<![A-Za-z0-9])AE\d{2}(?:\s?\d){19}(?!\d)", 0.8)],
            context=["iban", "account", "حساب"],
            supported_language=supported_language,
        )

    def validate_result(self, pattern_text: str) -> bool | None:
        compact = re.sub(r"\s+", "", pattern_text)
        return len(compact) == 23 and iban_valid(compact)


class EmailPatternRecognizer(PatternRecognizer):
    """Email addresses without top-level-domain validation.

    Presidio's built-in recognizer rejects unknown TLDs, which would let addresses on reserved
    or new domains (such as the `.example` addresses of the synthetic data) leak.
    """

    def __init__(self, supported_language: str = "en") -> None:
        super().__init__(
            supported_entity="EMAIL_ADDRESS",
            patterns=[
                Pattern("email", r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", 0.85)
            ],
            supported_language=supported_language,
        )


class PassportRecognizer(PatternRecognizer):
    """One letter + seven digits; matched without context (table cells hide the label)."""

    def __init__(self, supported_language: str = "en") -> None:
        super().__init__(
            supported_entity=PASSPORT,
            patterns=[Pattern("passport", r"(?<![A-Za-z0-9-])[A-Z]\d{7}(?![A-Za-z0-9])", 0.6)],
            context=["passport", "جواز"],
            supported_language=supported_language,
        )


# Generic organisation words: a spaCy "PERSON" ending in one of these is a company or office.
_ORGANISATION_WORDS = frozenset(
    {
        "llc", "ltd", "inc", "co", "corp", "plc", "systems", "system", "solutions", "technologies",
        "services", "labs", "group", "authority", "bank", "centre", "center", "department",
        "office", "company", "holdings", "partners", "consulting", "industries",
    }
)
# Generic procurement vocabulary: headings and labels the small spaCy model mistakes for people.
_DOCUMENT_WORDS = frozenset(
    {
        "bid", "bond", "guarantee", "region", "cloud", "licence", "license", "certificate",
        "schedule", "price", "terms", "warranty", "appendix", "declaration", "summary",
        "proposal", "tender", "requirements", "compliance", "personnel", "data", "hosting",
        "technical", "commercial", "security", "protection", "support", "implementation",
        "licensee", "bidder", "signatory", "authorised", "authorized", "issuing", "contact",
        "officer", "email", "mobile", "telephone", "name", "role", "item", "reference",
    }
)
_NAME_TOKEN = re.compile(r"^[A-Z][a-z]+(?:['-][A-Z]?[a-z]+)*$")


def plausible_ner_person(text: str) -> bool:
    """Filter for spaCy PERSON spans: the small model also tags titles, labels and companies.

    Accept two or three capitalised alphabetic words, the last of which is not an
    organisation word and none of which is procurement vocabulary. This trades recall
    (single names, lowercase names) for precision.
    """
    tokens = text.split()
    if not 2 <= len(tokens) <= 3:
        return False
    if not all(_NAME_TOKEN.match(t) for t in tokens):
        return False
    if tokens[-1].lower() in _ORGANISATION_WORDS:
        return False
    return not any(t.lower() in _DOCUMENT_WORDS for t in tokens)


class FilteredSpacyRecognizer(SpacyRecognizer):
    """spaCy NER restricted to plausible person names.

    The filter must run inside the recognizer: Presidio keeps only the strongest of several
    overlapping results, so an implausible NER span (score 0.85) would otherwise hide a correct
    gazetteer match (0.75) before any later filter could see it.
    """

    def analyze(  # type: ignore[no-untyped-def]
        self, text: str, entities: list[str], nlp_artifacts=None
    ) -> list[RecognizerResult]:
        results = super().analyze(text, entities, nlp_artifacts)
        return [
            r
            for r in results
            if r.entity_type != "PERSON" or plausible_ner_person(text[r.start : r.end])
        ]


class GazetteerNameRecognizer(PatternRecognizer):
    """Given name(s) + family name from the gazetteer; the only person detector for Arabic."""

    def __init__(self, supported_language: str) -> None:
        regex = (
            names.arabic_name_regex() if supported_language == "ar" else names.english_name_regex()
        )
        super().__init__(
            supported_entity="PERSON",
            patterns=[Pattern("gazetteer_name", regex, 0.75)],
            supported_language=supported_language,
            global_regex_flags=re.UNICODE,
        )

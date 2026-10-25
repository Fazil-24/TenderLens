"""Text normalisation for matching (never for display) and visual-order Arabic repair (§6.2)."""

from __future__ import annotations

import re
import unicodedata

from bidi.algorithm import get_display

_ARABIC_INDIC = "٠١٢٣٤٥٦٧٨٩"
_EXTENDED_INDIC = "۰۱۲۳۴۵۶۷۸۹"
_DIGITS = str.maketrans(_ARABIC_INDIC + _EXTENDED_INDIC, "0123456789" * 2)

# Arabic marks (harakat, superscript alef, Quranic annotations) and tatweel.
_REMOVE = re.compile(
    "[ؐ-ًؚ-ٰٟۖ-ۜ۟-۪ۨ-ۭـ"
    "­​-‏‪-‮⁠⁦-⁩﻿]"
)
_LETTERS = str.maketrans(
    {
        "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",  # alef variants -> bare alef
        "ى": "ي", "ی": "ي",  # alef maksura / Farsi yeh -> yaa
        "ة": "ه",  # taa marbuta -> haa
    }
)
_SPACE = re.compile(r"\s+")

# Arabic presentation forms: their presence means the text layer is shaped and in visual order.
_PRESENTATION = re.compile("[ﭐ-﷿ﹰ-﻿]")
# Runs of Latin letters / digits (phone numbers, IDs) must stay left-to-right when reordering.
_LTR_RUN = re.compile(
    r"[A-Za-z0-9+][A-Za-z0-9+./:@%,_\-]*(?: [A-Za-z0-9+][A-Za-z0-9+./:@%,_\-]*)*"
)
_LRE, _PDF = "‪", "‬"
# python-bidi reverses runs of Arabic-Indic digits (they should stay left-to-right).
_INDIC_RUN = re.compile("[٠-٩۰-۹][٠-٩۰-۹,./]*")


def reverse_indic_runs(text: str) -> str:
    """Undo python-bidi's reversal of Arabic-Indic digit runs (it applies in both directions)."""
    return _INDIC_RUN.sub(lambda m: m.group(0)[::-1], text)


def normalise(text: str) -> str:
    """Matching form: NFKC, strip diacritics/tatweel, unify alef/yaa/taa-marbuta, ASCII digits."""
    text = unicodedata.normalize("NFKC", text)
    text = _REMOVE.sub("", text)
    text = text.translate(_LETTERS).translate(_DIGITS)
    return _SPACE.sub(" ", text).strip()


def is_visual_arabic(text: str) -> bool:
    """True if the text contains shaped Arabic (presentation forms), i.e. visual-order output."""
    return _PRESENTATION.search(text) is not None


def visual_to_logical(visual: str) -> str:
    """Turn one shaped, visually ordered (left-to-right glyph order) line into logical text.

    The bidi reordering is its own inverse for a right-to-left line, provided Latin/digit runs
    are protected so they keep their internal order. Presentation forms are folded to base
    letters with NFKC afterwards (this also splits lam-alef ligatures).
    """
    protected = _LTR_RUN.sub(lambda m: f"{_LRE}{m.group(0)}{_PDF}", visual)
    logical = reverse_indic_runs(str(get_display(protected, base_dir="R")))
    return unicodedata.normalize("NFKC", logical)

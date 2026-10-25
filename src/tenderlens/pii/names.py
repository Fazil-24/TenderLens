"""Gazetteer of common Arabic / Emirati given and family names, for person detection.

spaCy has no Arabic NER model, and its English model misses many transliterated names, so
person detection combines the spaCy model (English) with these lists. A name is a given name
followed by a family name; a family name is either listed or any "Al <word>" / "ال<word>"
form. The lists are a general-purpose dictionary of common names, deliberately much larger than
any test data uses. Names outside them are NOT detected in Arabic text; see docs/DECISIONS.md.
"""

from __future__ import annotations

import re

# (english transliteration, arabic)
GIVEN_NAMES: tuple[tuple[str, str], ...] = (
    ("Ahmed", "أحمد"), ("Mohammed", "محمد"), ("Muhammad", "محمد"), ("Abdullah", "عبدالله"),
    ("Khalid", "خالد"), ("Omar", "عمر"), ("Yousef", "يوسف"), ("Yusuf", "يوسف"),
    ("Hassan", "حسن"), ("Hussain", "حسين"), ("Ali", "علي"), ("Rashid", "راشد"),
    ("Saeed", "سعيد"), ("Mansour", "منصور"), ("Sultan", "سلطان"), ("Majid", "ماجد"),
    ("Salem", "سالم"), ("Nasser", "ناصر"), ("Hamad", "حمد"), ("Hamdan", "حمدان"),
    ("Zayed", "زايد"), ("Faisal", "فيصل"), ("Tariq", "طارق"), ("Ibrahim", "إبراهيم"),
    ("Ismail", "إسماعيل"), ("Mustafa", "مصطفى"), ("Jassim", "جاسم"), ("Obaid", "عبيد"),
    ("Saif", "سيف"), ("Humaid", "حميد"), ("Ammar", "عمار"), ("Bilal", "بلال"),
    ("Hamza", "حمزة"), ("Karim", "كريم"), ("Walid", "وليد"), ("Adel", "عادل"),
    ("Samir", "سمير"), ("Jamal", "جمال"), ("Nabil", "نبيل"), ("Fahad", "فهد"),
    ("Badr", "بدر"), ("Hisham", "هشام"), ("Anwar", "أنور"), ("Marwan", "مروان"),
    ("Sami", "سامي"), ("Yasser", "ياسر"), ("Issa", "عيسى"), ("Ayman", "أيمن"),
    ("Fatima", "فاطمة"), ("Mariam", "مريم"), ("Maryam", "مريم"), ("Aisha", "عائشة"),
    ("Noura", "نورة"), ("Latifa", "لطيفة"), ("Salma", "سلمى"), ("Huda", "هدى"),
    ("Layla", "ليلى"), ("Hessa", "حصة"), ("Shamma", "شمة"), ("Moza", "موزة"),
    ("Khadija", "خديجة"), ("Amna", "آمنة"), ("Asma", "أسماء"), ("Sara", "سارة"),
    ("Reem", "ريم"), ("Rana", "رنا"), ("Lina", "لينا"), ("Nada", "ندى"),
    ("Hind", "هند"), ("Sumaya", "سمية"), ("Zainab", "زينب"), ("Amal", "أمل"),
    ("Samira", "سميرة"), ("Najla", "نجلاء"), ("Wafa", "وفاء"), ("Shaikha", "شيخة"),
    ("Mouza", "موزة"), ("Alia", "عالية"), ("Rawda", "روضة"), ("Sheikha", "شيخة"),
)

# Listed family names (transliteration without the leading "Al", arabic without the leading "ال").
FAMILY_NAMES: tuple[tuple[str, str], ...] = (
    ("Mansoori", "المنصوري"), ("Hashemi", "الهاشمي"), ("Suwaidi", "السويدي"),
    ("Zaabi", "الزعابي"), ("Ketbi", "الكتبي"), ("Mazrouei", "المزروعي"),
    ("Shamsi", "الشامسي"), ("Nuaimi", "النعيمي"), ("Dhaheri", "الظاهري"),
    ("Marri", "المري"), ("Falasi", "الفلاسي"), ("Blooshi", "البلوشي"),
    ("Maktoum", "المكتوم"), ("Nahyan", "النهيان"), ("Qasimi", "القاسمي"),
    ("Mualla", "المعلا"), ("Sharqi", "الشرقي"), ("Ameri", "العامري"),
    ("Kaabi", "الكعبي"), ("Muhairi", "المهيري"), ("Rumaithi", "الرميثي"),
    ("Hammadi", "الحمادي"), ("Hosani", "الحوسني"), ("Tamimi", "التميمي"),
    ("Jaber", "الجابر"), ("Shehhi", "الشحي"), ("Ghfeli", "الغفلي"),
    ("Qubaisi", "القبيسي"), ("Remeithi", "الرميثي"), ("Neyadi", "النيادي"),
    ("Mehairi", "المهيري"), ("Mazroui", "المزروعي"), ("Dhanhani", "الظنحاني"),
    ("Junaibi", "الجنيبي"), ("Yammahi", "اليماحي"), ("Awadhi", "العوضي"),
)

_ARABIC_LETTER = "ء-ي"
_DIACRITICS = "[ً-ْـ]*"
_FOLD = {
    "ا": "[اأإآٱ]", "أ": "[اأإآٱ]", "إ": "[اأإآٱ]", "آ": "[اأإآٱ]",
    "ي": "[يى]", "ى": "[يى]", "ه": "[هة]", "ة": "[هة]",
}


def arabic_fuzzy(word: str) -> str:
    """Regex for an Arabic word that tolerates alef/yaa/taa-marbuta variants, marks and tatweel."""
    parts = [_FOLD.get(ch, re.escape(ch)) for ch in word]
    return _DIACRITICS.join(parts)


def _alternation(patterns: list[str]) -> str:
    return "(?:" + "|".join(sorted(set(patterns), key=len, reverse=True)) + ")"


def english_name_regex() -> str:
    given = _alternation([re.escape(en) for en, _ in GIVEN_NAMES])
    family = _alternation(
        [r"Al[\s-][A-Z][A-Za-z]+"] + [re.escape(en) for en, _ in FAMILY_NAMES]
    )
    return rf"\b{given}(?:\s+{given})*\s+{family}\b"


# Given names that are also everyday Arabic words ("on", "good", "hope", "guidance", ...).
# After one of these only a *listed* family name counts, so "علي المعالم" (on the milestones)
# or "حسن التنفيذ" (good performance) is not read as a person.
AMBIGUOUS_GIVEN_AR = frozenset(
    [
        "علي", "حسن", "أمل", "هدى", "سعيد", "كريم", "جمال", "نبيل", "عادل",
        "بدر", "سامي", "وفاء", "ندى", "سيف", "سالم", "ناصر", "حمد",
    ]
)


def arabic_name_regex() -> str:
    any_given = _alternation([arabic_fuzzy(ar) for _, ar in GIVEN_NAMES])
    clear_given = _alternation(
        [arabic_fuzzy(ar) for _, ar in GIVEN_NAMES if ar not in AMBIGUOUS_GIVEN_AR]
    )
    ambiguous_given = _alternation([arabic_fuzzy(ar) for ar in AMBIGUOUS_GIVEN_AR])
    listed = _alternation([arabic_fuzzy(ar) for _, ar in FAMILY_NAMES])
    any_family = _alternation([rf"ال[{_ARABIC_LETTER}]{{2,}}", listed])
    edge_before = rf"(?<![{_ARABIC_LETTER}])"
    edge_after = rf"(?![{_ARABIC_LETTER}])"
    return (
        rf"{edge_before}(?:{clear_given}(?:\s+{any_given})*\s+{any_family}"
        rf"|{ambiguous_given}(?:\s+{any_given})*\s+{listed}){edge_after}"
    )

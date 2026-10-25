from __future__ import annotations

import pytest

from tenderlens.core.normalise import (
    is_visual_arabic,
    normalise,
    reverse_indic_runs,
    visual_to_logical,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Hello \n\t World  ", "Hello World"),  # whitespace collapsed
        ("مُحَمَّد", "محمد"),  # diacritics stripped
        ("الــــرياض", "الرياض"),  # tatweel stripped
        ("أحمد إبراهيم آدم ٱلله", "احمد ابراهيم ادم الله"),  # alef variants unified
        ("مصطفى", "مصطفي"),  # alef maksura -> yaa
        ("شركة", "شركه"),  # taa marbuta -> haa
        ("٢٠٢٦/١٠/٠٥", "2026/10/05"),  # Arabic-Indic digits
        ("۱۲۳", "123"),  # extended Arabic-Indic digits
        ("ﻡﺮﺣﺒﺎ", "مرحبا"),  # presentation forms folded by NFKC
        ("ﻻ", "لا"),  # lam-alef ligature split
        ("A‎B‬", "AB"),  # bidi control characters removed
        ("ＡＢＣ １２３", "ABC 123"),  # full-width forms
        ("", ""),
    ],
)
def test_normalise(raw: str, expected: str) -> None:
    assert normalise(raw) == expected


def test_normalise_is_idempotent_and_leaves_latin_case_alone() -> None:
    once = normalise("Trade Licence TL-123456 رقم ٤٥")
    assert once == "Trade Licence TL-123456 رقم 45"
    assert normalise(once) == once


def test_equivalent_spellings_match_after_normalisation() -> None:
    assert normalise("شهادة القيمة المضافة المحلية") == normalise("شَهَادَه الْقِيمَة المضافه المحليه")


def test_is_visual_arabic() -> None:
    assert is_visual_arabic("ﻡﺮﺣﺒﺎ")
    assert not is_visual_arabic("مرحبا")
    assert not is_visual_arabic("plain English")


LOGICAL_SAMPLES = [
    "أقر أنا سلمى المري، حامل الهوية الإماراتية رقم 784-1996-1447912-1، هاتف متحرك +971 55 555 4822، بالنيابة",
    "رقم الرخصة: TL-619137 ساري حتى ٢٠٢٧/٠٤/٠٣",
    "مبلغ الضمان ٨٦,٤٠١ درهم (٢% من إجمالي سعر العرض)",
    "تتبع الضوابط معيار ISO/IEC 27001 ومعايير ضمان المعلومات",
    "الدعم المُدار والاستضافة (شهرياً) ٣٦ ٢٦,٤٠٠",
    "كلمات عربية فقط بدون أرقام",
]


@pytest.mark.parametrize("logical", LOGICAL_SAMPLES)
def test_visual_to_logical_inverts_the_generator_shaping(logical: str) -> None:
    """The generator's visual-order Arabic must come back as the original logical text."""
    from evals.synth.layout import shape  # same bidi/reshaping the PDFs were drawn with

    visual = shape(logical, rtl=True)
    assert is_visual_arabic(visual)
    assert normalise(visual_to_logical(visual)) == normalise(logical)


def test_reverse_indic_runs() -> None:
    assert reverse_indic_runs("٠٦٠,٠٢٣,٤ درهم") == "٤,٣٢٠,٠٦٠ درهم"
    assert reverse_indic_runs("no digits 123") == "no digits 123"

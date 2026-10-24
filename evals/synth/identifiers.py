"""Fictional people, companies and well-formed fake identifiers (spec §11.1).

Everything here is invented. Identifiers pass their format checks (Luhn / IBAN mod-97) so PII
recognizers can be tested on realistic shapes. Phone numbers use a visibly synthetic `555` block.
Any resemblance to real people or organisations is coincidental.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

AUTHORITY_EN = "Emirate Public Services Authority"
AUTHORITY_AR = "هيئة خدمات الإمارة العامة"
FICTIONAL_NOTE_EN = "FICTIONAL - synthetic document for software testing"
FICTIONAL_NOTE_AR = "وثيقة وهمية - بيانات اصطناعية لاختبار البرمجيات"

# (english, arabic)
_FIRST = [
    ("Ahmed", "أحمد"), ("Khalid", "خالد"), ("Omar", "عمر"), ("Yousef", "يوسف"),
    ("Hassan", "حسن"), ("Rashid", "راشد"), ("Saeed", "سعيد"), ("Mansour", "منصور"),
    ("Fatima", "فاطمة"), ("Mariam", "مريم"), ("Aisha", "عائشة"), ("Noura", "نورة"),
    ("Latifa", "لطيفة"), ("Salma", "سلمى"), ("Huda", "هدى"), ("Layla", "ليلى"),
]
_FAMILY = [
    ("Al Mansoori", "المنصوري"), ("Al Hashemi", "الهاشمي"), ("Al Suwaidi", "السويدي"),
    ("Al Zaabi", "الزعابي"), ("Al Ketbi", "الكتبي"), ("Al Mazrouei", "المزروعي"),
    ("Al Shamsi", "الشامسي"), ("Al Nuaimi", "النعيمي"), ("Al Dhaheri", "الظاهري"),
    ("Al Marri", "المري"), ("Al Falasi", "الفلاسي"), ("Al Blooshi", "البلوشي"),
]
_COMPANY_PREFIX = [
    ("Zafran", "زعفران"), ("Marjan", "مرجان"), ("Sahab", "سحاب"), ("Tilal", "تلال"),
    ("Wahat", "واحات"), ("Nujoom", "نجوم"), ("Rimal", "رمال"), ("Barq", "برق"),
    ("Dhurra", "درة"), ("Qamar", "قمر"), ("Hadaf", "هدف"), ("Lamsa", "لمسة"),
    ("Nabdh", "نبض"), ("Sanabil", "سنابل"), ("Tayf", "طيف"), ("Jawhar", "جوهر"),
    ("Safeer", "سفير"), ("Ofoq", "أفق"), ("Dana", "دانة"), ("Rawabi", "روابي"),
    ("Hilal", "هلال"), ("Sadaa", "صدى"),
]
_COMPANY_SUFFIX = [
    ("Voice Systems", "لأنظمة الصوت"), ("Dialog Technologies", "للتقنيات الحوارية"),
    ("Cognitive Solutions", "للحلول الذكية"), ("Contact Labs", "لمختبرات الاتصال"),
    ("Digital Services", "للخدمات الرقمية"), ("Connect Systems", "لأنظمة الاتصال"),
]
_BANKS = [("Gulf Meridian Bank", "بنك الخليج ميريديان"), ("Sandline Commercial Bank", "بنك ساندلاين التجاري")]
_PASSPORT_LETTERS = "ABCDEFGHJKLMNPRSTUVWXYZ"


@dataclass(frozen=True)
class Bilingual:
    en: str
    ar: str

    def get(self, lang: str) -> str:
        return self.ar if lang == "ar" else self.en


@dataclass(frozen=True)
class Person:
    name: Bilingual
    email: str
    mobile: str
    emirates_id: str
    passport: str


@dataclass(frozen=True)
class Company:
    name: Bilingual
    slug: str
    licence_no: str
    icv_cert_no: str
    bank: Bilingual
    iban: str
    landline: str
    signatory: Person
    project_manager: Person
    staff: tuple[Person, ...]


def luhn_check_digit(digits: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def make_emirates_id(rng: random.Random) -> str:
    year = rng.randint(1965, 1998)
    serial = f"{rng.randint(0, 9_999_999):07d}"
    body = f"784{year}{serial}"
    return f"784-{year}-{serial}-{luhn_check_digit(body)}"


def luhn_valid(digits: str) -> bool:
    return luhn_check_digit(digits[:-1]) == digits[-1]


def iban_check_digits(bban: str) -> str:
    rearranged = bban + "AE00"
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return f"{98 - int(numeric) % 97:02d}"


def make_iban(rng: random.Random) -> str:
    bban = "099" + "".join(str(rng.randint(0, 9)) for _ in range(16))
    return f"AE{iban_check_digits(bban)}{bban}"


def iban_valid(iban: str) -> bool:
    rearranged = iban[4:] + iban[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


def make_mobile(rng: random.Random) -> str:
    return f"+971 5{rng.choice('024568')} 555 {rng.randint(0, 9999):04d}"


def make_landline(rng: random.Random) -> str:
    return f"+971 {rng.choice('24')} 555 {rng.randint(0, 9999):04d}"


def make_passport(rng: random.Random) -> str:
    return rng.choice(_PASSPORT_LETTERS) + f"{rng.randint(0, 9_999_999):07d}"


def _make_person(rng: random.Random, slug: str) -> Person:
    first = rng.choice(_FIRST)
    family = rng.choice(_FAMILY)
    local = f"{first[0].lower()}.{family[0].lower().replace(' ', '')}"
    return Person(
        name=Bilingual(f"{first[0]} {family[0]}", f"{first[1]} {family[1]}"),
        email=f"{local}@{slug}.example",
        mobile=make_mobile(rng),
        emirates_id=make_emirates_id(rng),
        passport=make_passport(rng),
    )


def make_companies(rng: random.Random, count: int) -> list[Company]:
    combos = [(p, s) for p in _COMPANY_PREFIX for s in _COMPANY_SUFFIX]
    chosen = rng.sample(combos, count)
    companies = []
    for prefix, suffix in chosen:
        slug = (prefix[0] + suffix[0].split()[0]).lower()
        bank = rng.choice(_BANKS)
        companies.append(
            Company(
                name=Bilingual(f"{prefix[0]} {suffix[0]} LLC", f"{prefix[1]} {suffix[1]} ذ.م.م"),
                slug=slug,
                licence_no=f"TL-{rng.randint(100000, 999999)}",
                icv_cert_no=f"ICV-{rng.randint(10000, 99999)}",
                bank=Bilingual(*bank),
                iban=make_iban(rng),
                landline=make_landline(rng),
                signatory=_make_person(rng, slug),
                project_manager=_make_person(rng, slug),
                staff=tuple(_make_person(rng, slug) for _ in range(3)),
            )
        )
    return companies


def make_rfp_contact(rng: random.Random) -> tuple[Person, str]:
    person = _make_person(rng, "epsa")
    return person, make_landline(rng)

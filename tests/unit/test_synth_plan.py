from __future__ import annotations

import random
import re
from collections import Counter

from evals.generate import DEFAULT_SEED, price_outliers
from evals.synth.identifiers import (
    iban_valid,
    luhn_valid,
    make_companies,
    make_emirates_id,
    make_iban,
    make_landline,
    make_mobile,
    make_passport,
)
from evals.synth.plan import BID_COUNT, DEFECTS, DEMO_SET, GROUP_SIZE, build_plans


def test_identifiers_are_well_formed() -> None:
    rng = random.Random(1)
    for _ in range(200):
        eid = make_emirates_id(rng)
        assert re.fullmatch(r"784-(19[6-9]\d)-\d{7}-\d", eid)
        assert luhn_valid(eid.replace("-", ""))
        iban = make_iban(rng)
        assert re.fullmatch(r"AE\d{21}", iban) and iban_valid(iban)
        assert re.fullmatch(r"\+971 5[024568] 555 \d{4}", make_mobile(rng))
        assert re.fullmatch(r"\+971 [24] 555 \d{4}", make_landline(rng))
        assert re.fullmatch(r"[A-Z]\d{7}", make_passport(rng))


def test_iban_validator_rejects_a_corrupted_iban() -> None:
    iban = make_iban(random.Random(2))
    corrupted = iban[:-1] + str((int(iban[-1]) + 1) % 10)
    assert iban_valid(iban) and not iban_valid(corrupted)


def test_companies_are_unique_and_deterministic() -> None:
    a = make_companies(random.Random("x"), BID_COUNT)
    b = make_companies(random.Random("x"), BID_COUNT)
    assert a == b
    assert len({c.name.en for c in a}) == BID_COUNT
    assert len({c.licence_no for c in a}) == BID_COUNT


def test_plan_shape_matches_spec() -> None:
    plans = build_plans(DEFAULT_SEED)
    assert len(plans) == BID_COUNT
    scanned = sum(p.scanned for p in plans)
    assert scanned / BID_COUNT == 0.25
    assert {p.lang for p in plans} == {"en", "ar"}
    assert Counter(d for p in plans for d in p.defects).keys() == set(DEFECTS)
    assert not [p for p in plans if p.scanned and p.has("injection_hidden")]
    assert any(p.indic_digits for p in plans if p.lang == "ar")
    assert not any(p.indic_digits for p in plans if p.lang == "en")


def test_demo_set_is_a_c_b_as_specified() -> None:
    plans = {p.index: p for p in build_plans(DEFAULT_SEED)}
    a, b, c = (plans[DEMO_SET[k]] for k in "ABC")
    assert not a.defects
    assert b.defects == {"icv_appendix"}
    assert c.lang == "ar" and c.scanned and c.defects == {"price_low"}


def test_plan_is_deterministic_and_seed_sensitive() -> None:
    assert build_plans(7) == build_plans(7)
    assert build_plans(7) != build_plans(8)


def test_at_most_one_price_outlier_per_group() -> None:
    plans = build_plans(DEFAULT_SEED)
    for start in range(0, BID_COUNT, GROUP_SIZE):
        group = plans[start : start + GROUP_SIZE]
        assert sum(p.has("price_low") or p.has("price_high") for p in group) <= 1


def test_price_outlier_rule() -> None:
    found = price_outliers({"a": 100, "b": 105, "c": 95, "d": 40, "e": 190})
    assert found["d"]["type"] == "PRICE_OUTLIER_LOW"
    assert found["e"]["type"] == "PRICE_OUTLIER_HIGH"
    assert set(found) == {"d", "e"}
    assert price_outliers({"a": 100, "b": 130, "c": 70}, threshold_pct=40.0) == {}

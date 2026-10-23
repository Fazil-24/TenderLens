from __future__ import annotations

import pytest
from pydantic import ValidationError

from tenderlens.core.models import (
    CriteriaSet,
    Evidence,
    Override,
    Page,
    PageSource,
    ScoreFinding,
    Section,
    WeightedCriterion,
)


def _criterion(cid: str, weight: float) -> WeightedCriterion:
    return WeightedCriterion(
        id=cid,
        name=cid,
        description="d",
        weight=weight,
        max_score=10,
        scoring_guidance="g",
        source=Evidence(quote="q", page=1),
    )


def test_criteria_weights_must_sum_to_100() -> None:
    ok = CriteriaSet(
        tender_id="t", mandatory=[], weighted=[_criterion("a", 70), _criterion("b", 30)]
    )
    assert ok.version == 1
    with pytest.raises(ValidationError, match="sum to 100"):
        CriteriaSet(
            tender_id="t", mandatory=[], weighted=[_criterion("a", 70), _criterion("b", 20)]
        )


def test_score_cannot_exceed_max() -> None:
    with pytest.raises(ValidationError, match="exceeds max_score"):
        ScoreFinding(
            tender_id="t", bid_id="b", confidence=0.9, criterion_id="c", score=11, max_score=10
        )


def test_score_allows_at_most_three_evidence_items() -> None:
    ev = [Evidence(quote="q", page=1)] * 4
    with pytest.raises(ValidationError):
        ScoreFinding(
            tender_id="t", bid_id="b", confidence=0.9, criterion_id="c", score=5, max_score=10,
            evidence=ev,
        )


def test_override_requires_non_blank_reason() -> None:
    with pytest.raises(ValidationError):
        Override(finding_id="f", officer="o", old_value="PASS", new_value="FAIL", reason="")
    with pytest.raises(ValidationError, match="non-blank"):
        Override(finding_id="f", officer="o", old_value="PASS", new_value="FAIL", reason="   ")
    assert Override(
        finding_id="f", officer="o", old_value="PASS", new_value="FAIL", reason="expired licence"
    ).id.startswith("ovr_")


def test_section_page_range_validated() -> None:
    with pytest.raises(ValidationError):
        Section(id="s", title="t", start_page=3, end_page=2)


def test_models_forbid_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        Page.model_validate(
            {"number": 1, "text": "x", "normalised_text": "x", "source": "OCR", "bogus": 1}
        )
    assert Page(number=1, text="x", normalised_text="x", source=PageSource.OCR).flags == []

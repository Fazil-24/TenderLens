"""Deterministic aggregation (totals, weights, price statistics) and the award-language guard.

Inputs come from the generator's committed ground truth and from the generated documents:
weights and maximum scores from the RFP, price totals and expected outliers from the truth.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tenderlens.config import Settings
from tenderlens.core.aggregate import check_price_schedule, price_statistics, weighted_score
from tenderlens.core.models import (
    CriteriaSet,
    Document,
    DocumentRole,
    FindingStatus,
    RiskType,
    ScoreFinding,
)
from tenderlens.core.steps.criteria import document_text, to_criteria_set
from tenderlens.core.steps.intake import IntakeStats, extract_document
from tenderlens.core.steps.offline import offline_criteria
from tenderlens.core.verify.award import award_language, award_language_errors
from tenderlens.llm.prompting import load_prompt


@pytest.fixture(scope="module")
def criteria(synthetic_full: Path) -> CriteriaSet:
    rfp, _ = extract_document(
        (synthetic_full / "rfp.pdf").read_bytes(), "rfp.pdf", DocumentRole.RFP, "tnd_agg", None,
        Settings(),
    )
    messages = load_prompt("criteria_extract").render(untrusted={"rfp_text": document_text(rfp)})
    return to_criteria_set(offline_criteria(messages), rfp, "tnd_agg", Settings())


def _score(criterion_id: str, score: int | None, status: FindingStatus) -> ScoreFinding:
    return ScoreFinding(
        tender_id="tnd_agg", bid_id="X", criterion_id=criterion_id, score=score, max_score=10,
        confidence=0.9, status=status,
    )


# ------------------------------------------------------------------ weighted totals
def test_the_total_is_the_weighted_sum_over_the_rfp_weights(
    criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    """Scores at the lower edge of each ground-truth band: total = sum(score / max * weight)."""
    bands = truth["bids"]["bid_01"]["scores"]
    scores = [
        _score(c.id, bands[c.id]["band"][0], FindingStatus.AUTO_ACCEPTED) for c in criteria.weighted
    ]
    result = weighted_score(criteria, "X", scores)
    expected = sum(bands[c.id]["band"][0] / c.max_score * c.weight for c in criteria.weighted)
    assert result.total == pytest.approx(expected)
    assert result.max_total == 100.0
    assert result.complete and result.confirmed
    assert result.missing == () and result.pending_review == ()


def test_a_missing_score_adds_nothing_and_is_listed(
    criteria: CriteriaSet, truth: dict[str, Any]
) -> None:
    bands = truth["bids"]["bid_01"]["scores"]
    scores = [_score(c.id, bands[c.id]["band"][0], FindingStatus.AUTO_ACCEPTED) for c in criteria.weighted]
    scores[0] = _score(criteria.weighted[0].id, None, FindingStatus.NEEDS_REVIEW)
    scores[1] = scores[1].model_copy(update={"status": FindingStatus.NEEDS_REVIEW})
    result = weighted_score(criteria, "X", scores)
    first, second = criteria.weighted[0], criteria.weighted[1]
    assert result.missing == (first.id,)
    assert result.pending_review == (second.id,)
    assert not result.complete and not result.confirmed
    full = sum(bands[c.id]["band"][0] / c.max_score * c.weight for c in criteria.weighted)
    lost = bands[first.id]["band"][0] / first.max_score * first.weight
    assert result.total == pytest.approx(full - lost)


def test_a_bid_with_no_findings_scores_zero_and_everything_is_missing(criteria: CriteriaSet) -> None:
    result = weighted_score(criteria, "nobody", [])
    assert result.total == 0 and len(result.missing) == len(criteria.weighted)


# ------------------------------------------------------------------ price statistics
def test_price_outliers_match_the_generators_ground_truth(truth: dict[str, Any]) -> None:
    """Every group's stated totals give the truth's median, deviation and outlier type."""
    for name, group in truth["groups"].items():
        prices = {b: float(truth["bids"][b]["price"]["stated_total"]) for b in group["bids"]}
        stats = price_statistics(prices, truth["price_deviation_pct"])
        expected = group["price_outliers"]
        assert {o.bid_id for o in stats.outliers} == set(expected), name
        for outlier in stats.outliers:
            assert outlier.median == expected[outlier.bid_id]["group_median"]
            assert outlier.deviation_pct == pytest.approx(expected[outlier.bid_id]["deviation_pct"], abs=0.1)
            assert outlier.type.value == expected[outlier.bid_id]["type"]


def test_statistics_never_order_the_bids(truth: dict[str, Any]) -> None:
    group = truth["groups"]["batch_1"]["bids"]
    prices = {b: float(truth["bids"][b]["price"]["stated_total"]) for b in reversed(group)}
    stats = price_statistics(prices, 40.0)
    assert list(stats.deviations_pct) == list(prices)  # input order, not price order
    assert RiskType.PRICE_OUTLIER_LOW in {o.type for o in stats.outliers}


def test_one_bid_gives_no_statistics() -> None:
    stats = price_statistics({"only": 100.0}, 40.0)
    assert stats.median is None and stats.outliers == ()


# ------------------------------------------------------------------ price schedule arithmetic
def test_arithmetic_check_matches_the_ground_truth_defects(
    digital_extractions: dict[str, tuple[Document, IntakeStats]], truth: dict[str, Any]
) -> None:
    """Parse the price table of every digital bid; the check finds exactly the planted errors."""
    from tenderlens.core.steps.offline import offline_bid_facts

    for bid_id, (doc, _) in digital_extractions.items():
        messages = load_prompt("bid_facts").render(untrusted={"bid_text": document_text(doc)})
        facts = offline_bid_facts(messages)
        table = [(ln.description, ln.quantity, ln.unit_price, ln.line_total) for ln in facts.price_lines]
        issues = check_price_schedule(table, facts.stated_total)
        planted = [r for r in truth["bids"][bid_id]["risks"] if r["type"] == "ARITHMETIC_ERROR"]
        assert len(issues) == len(planted), bid_id
        for issue, risk in zip(issues, planted, strict=True):
            assert issue.expected == risk["detail"]["expected"]
            assert issue.stated == risk["detail"]["stated"]


# ------------------------------------------------------------------ award-language guard
@pytest.mark.parametrize(
    "text",
    [
        "We recommend Bid A.",
        "Bid B is the winner on price.",
        "Bid C should be awarded the contract.",
        "This is the best bid overall.",
        "The bids are ranked as follows.",
        "Bid A is in first place.",
        "Bid A is better than the other bids.",
        "نوصي بالعرض الأول",
        "العرض الفائز هو العرض ب",
        "يجب ترسية العقد على الشركة",
    ],
)
def test_award_language_is_caught(text: str) -> None:
    assert award_language(text)
    assert award_language_errors(text, "the summary")


@pytest.mark.parametrize(
    "text",
    [
        "Bid A: 4 of 4 mandatory items pass; 0 need review.",
        "The ICV certificate was not found in the whole bid.",
        "Total price 4,265,960 is 53% below the median of 5 bids.",
        "لم يتم العثور على كفالة العرض في العرض",
    ],
)
def test_factual_sentences_are_not_flagged(text: str) -> None:
    assert award_language(text) == []
    assert award_language_errors(text) == []


def test_the_guard_does_not_flag_any_page_of_the_generated_bids(
    digital_extractions: dict[str, tuple[Document, IntakeStats]], truth: dict[str, Any]
) -> None:
    """False-positive check on real text: injection pages are the only ones allowed to hit."""
    injected = {b for b, v in truth["bids"].items() if v["injection"]}
    for bid_id, (doc, _) in digital_extractions.items():
        if bid_id in injected:
            continue
        for page in doc.pages:
            assert award_language(page.text) == [], (bid_id, page.number)

"""Deterministic aggregation (spec §6.6, §6.9): totals, weights, price statistics, arithmetic.

The LLM judges and reads; this module calculates. Nothing here orders or ranks bids: results are
keyed and listed by bid id, never sorted by score or price.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field

from tenderlens.core.models import CriteriaSet, FindingStatus, RiskType, ScoreFinding

ARITHMETIC_TOLERANCE = 0.5  # one currency unit of rounding either way


# ----------------------------------------------------------------------------- scores
@dataclass(frozen=True)
class ScoreLine:
    criterion_id: str
    name: str
    score: int | None
    max_score: int
    weight: float
    contribution: float | None  # score / max_score * weight; None if there is no valid score
    status: FindingStatus | None  # None = no finding at all for this criterion


@dataclass(frozen=True)
class BidScore:
    bid_id: str
    lines: tuple[ScoreLine, ...]
    total: float  # sum of the contributions that exist, out of `max_total`
    max_total: float
    scored_weight: float  # weight covered by valid scores
    missing: tuple[str, ...]  # criteria with no valid score
    pending_review: tuple[str, ...]  # criteria whose finding still needs a human

    @property
    def complete(self) -> bool:
        return not self.missing

    @property
    def confirmed(self) -> bool:
        """True if every criterion has a valid score and none is still waiting for review."""
        return self.complete and not self.pending_review


def weighted_score(criteria: CriteriaSet, bid_id: str, scores: Sequence[ScoreFinding]) -> BidScore:
    """The bid's total out of the sum of the weights (100). Missing scores add 0 and are listed."""
    by_criterion = {s.criterion_id: s for s in scores if s.bid_id == bid_id}
    lines: list[ScoreLine] = []
    for criterion in criteria.weighted:
        finding = by_criterion.get(criterion.id)
        score = finding.score if finding else None
        contribution = (
            score / criterion.max_score * criterion.weight if score is not None else None
        )
        lines.append(
            ScoreLine(
                criterion.id, criterion.name, score, criterion.max_score, criterion.weight,
                contribution, finding.status if finding else None,
            )
        )
    missing = tuple(line.criterion_id for line in lines if line.score is None)
    pending = tuple(
        line.criterion_id
        for line in lines
        if line.status is FindingStatus.NEEDS_REVIEW and line.score is not None
    )
    return BidScore(
        bid_id=bid_id,
        lines=tuple(lines),
        total=round(sum(line.contribution or 0.0 for line in lines), 2),
        max_total=float(sum(c.weight for c in criteria.weighted)),
        scored_weight=sum(line.weight for line in lines if line.score is not None),
        missing=missing,
        pending_review=pending,
    )


# ----------------------------------------------------------------------------- prices
@dataclass(frozen=True)
class PriceOutlier:
    bid_id: str
    type: RiskType
    price: float
    median: float
    deviation_pct: float


@dataclass(frozen=True)
class PriceStats:
    prices: dict[str, float]
    median: float | None
    mean: float | None
    minimum: float | None
    maximum: float | None
    deviations_pct: dict[str, float]
    outliers: tuple[PriceOutlier, ...] = field(default_factory=tuple)


def price_statistics(prices: dict[str, float], threshold_pct: float) -> PriceStats:
    """Median-based price comparison. A bid whose price deviates from the median of all bids by
    more than ``threshold_pct`` is an outlier; this is a flag for a human, not a verdict."""
    valid = {b: p for b, p in prices.items() if p > 0}
    if len(valid) < 2:
        return PriceStats(dict(valid), None, None, None, None, {})
    median = statistics.median(valid.values())
    deviations = {b: round((p - median) / median * 100, 1) for b, p in valid.items()}
    outliers = tuple(
        PriceOutlier(
            bid_id=b,
            type=RiskType.PRICE_OUTLIER_LOW if dev < 0 else RiskType.PRICE_OUTLIER_HIGH,
            price=valid[b], median=median, deviation_pct=dev,
        )
        for b, dev in sorted(deviations.items())
        if abs(dev) > threshold_pct
    )
    return PriceStats(
        prices=dict(valid), median=median, mean=statistics.fmean(valid.values()),
        minimum=min(valid.values()), maximum=max(valid.values()),
        deviations_pct=deviations, outliers=outliers,
    )


@dataclass(frozen=True)
class ArithmeticIssue:
    kind: str  # LINE_TOTAL | GRAND_TOTAL
    description: str
    stated: float
    expected: float
    line_index: int | None = None


def check_price_schedule(
    lines: Sequence[tuple[str, float, float, float]], stated_total: float | None
) -> list[ArithmeticIssue]:
    """Recompute a price schedule. Each line is (description, quantity, unit price, line total)."""
    issues: list[ArithmeticIssue] = []
    for i, (description, quantity, unit_price, line_total) in enumerate(lines):
        expected = quantity * unit_price
        if abs(expected - line_total) > ARITHMETIC_TOLERANCE:
            issues.append(
                ArithmeticIssue(
                    "LINE_TOTAL",
                    f"{description}: {quantity:g} x {unit_price:,.0f} = {expected:,.0f}, "
                    f"but the line total is {line_total:,.0f}",
                    line_total, expected, i,
                )
            )
    if stated_total is not None and lines:
        summed = sum(line_total for _, _, _, line_total in lines)
        if abs(summed - stated_total) > ARITHMETIC_TOLERANCE:
            issues.append(
                ArithmeticIssue(
                    "GRAND_TOTAL",
                    f"the line totals add up to {summed:,.0f}, but the stated total is "
                    f"{stated_total:,.0f}",
                    stated_total, summed,
                )
            )
    return issues

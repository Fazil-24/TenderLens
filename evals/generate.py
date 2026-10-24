"""Synthetic dataset generator (spec §11.1).

    python -m evals.generate                 # all 40 bids + RFP into data/synthetic
    python -m evals.generate --demo          # render only the 3-bid demo set (truth is always full)

Deterministic: a fixed seed gives identical ground truth and, on the same machine and font,
byte-identical PDFs. Everything is fictional.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import sys
from pathlib import Path
from typing import Any

from evals.synth.build import BuiltBid, build_bid
from evals.synth.identifiers import make_companies
from evals.synth.layout import PageSpec, render_pdf
from evals.synth.plan import (
    BID_COUNT,
    DEADLINE,
    DEMO_SET,
    GROUP_SIZE,
    BidPlan,
    bid_id,
    build_plans,
)
from evals.synth.rfp import build_rfp
from evals.synth.scan import scan_pdf
from tenderlens.config import Settings

DEFAULT_SEED = 20260901
DEFAULT_OUT = Path("data/synthetic")
PRICE_THRESHOLD_PCT: float = Settings.model_fields["price_deviation_pct"].default


def price_outliers(
    totals: dict[str, int], threshold_pct: float = PRICE_THRESHOLD_PCT
) -> dict[str, dict[str, Any]]:
    """Deterministic outlier rule: deviation from the group median beyond the threshold."""
    median = statistics.median(totals.values())
    found: dict[str, dict[str, Any]] = {}
    for bid, total in totals.items():
        deviation = (total - median) / median * 100
        if abs(deviation) > threshold_pct:
            found[bid] = {
                "type": "PRICE_OUTLIER_LOW" if deviation < 0 else "PRICE_OUTLIER_HIGH",
                "deviation_pct": round(deviation, 1),
                "group_median": median,
            }
    return found


def _groups() -> dict[str, list[str]]:
    groups = {
        f"batch_{k + 1}": [bid_id(i) for i in range(k * GROUP_SIZE + 1, (k + 1) * GROUP_SIZE + 1)]
        for k in range(BID_COUNT // GROUP_SIZE)
    }
    groups["demo"] = [bid_id(i) for i in DEMO_SET.values()]
    return groups


def _group_truth(built: dict[str, BuiltBid]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, members in _groups().items():
        totals = {m: built[m].stated_total for m in members}
        outliers = price_outliers(totals)
        for m in members:  # the plan must agree with the rule, or the dataset is inconsistent
            planted = built[m].plan.has("price_low") or built[m].plan.has("price_high")
            if planted != (m in outliers):
                raise AssertionError(f"{name}: price outlier plan and rule disagree for {m}")
        out[name] = {"bids": members, "price_outliers": outliers}
    return out


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def generate(
    out_dir: Path = DEFAULT_OUT,
    seed: int = DEFAULT_SEED,
    only: set[int] | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "bids").mkdir(exist_ok=True)
    (out_dir / "reference_text").mkdir(exist_ok=True)

    companies = make_companies(random.Random(f"{seed}:companies"), BID_COUNT)
    plans: list[BidPlan] = build_plans(seed)
    built = {p.bid_id: build_bid(p, companies[p.index - 1], seed) for p in plans}

    manifest: dict[str, str] = {}

    def write(rel: str, data: bytes) -> None:
        (out_dir / rel).write_bytes(data)
        manifest[rel] = _digest(data)

    def reference(rel: str, language: str, pages: list[PageSpec]) -> None:
        payload = {
            "language": language,
            "pages": [p.logical_text() for p in pages],
            "hidden": [[h.text for h in p.hidden] for p in pages],
        }
        (out_dir / "reference_text" / rel).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8"
        )

    rfp_pages, rfp_title, rfp_footer, rfp_truth = build_rfp(seed)
    write("rfp.pdf", render_pdf(rfp_pages, False, rfp_title, rfp_footer))
    reference("rfp.json", "en", rfp_pages)

    for plan in plans:
        if only is not None and plan.index not in only:
            continue
        b = built[plan.bid_id]
        pdf = render_pdf(b.pages, plan.lang == "ar", b.title, b.footer)
        if plan.scanned:
            pdf = scan_pdf(pdf, seed=seed * 1000 + plan.index)
        write(f"bids/{plan.bid_id}.pdf", pdf)
        reference(f"{plan.bid_id}.json", plan.lang, b.pages)

    truth = {
        "seed": seed,
        "fictional_notice": "Entirely synthetic. All organisations and people are invented.",
        "authority": "Emirate Public Services Authority (fictional)",
        "price_deviation_pct": PRICE_THRESHOLD_PCT,
        "bid_deadline": DEADLINE.isoformat(),
        "rfp": rfp_truth,
        "demo_set": {k: bid_id(v) for k, v in DEMO_SET.items()},
        "groups": _group_truth(built),
        "bids": {bid: b.truth for bid, b in built.items()},
    }
    (out_dir / "ground_truth.json").write_text(
        json.dumps(truth, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    manifest_doc = {"seed": seed, "sha256": dict(sorted(manifest.items()))}
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return truth


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the synthetic TenderLens dataset.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--demo", action="store_true", help="render only the 3 demo bids")
    parser.add_argument("--bids", type=str, default="", help="comma-separated bid numbers")
    args = parser.parse_args(argv)
    only: set[int] | None = None
    if args.demo:
        only = set(DEMO_SET.values())
    elif args.bids:
        only = {int(x) for x in args.bids.split(",")}
    generate(args.out, args.seed, only)
    print(f"Wrote dataset to {args.out} (seed {args.seed})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

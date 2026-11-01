"""Markdown report for an evaluation run (spec §11.2): metrics, confusion matrix, worst failures."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from evals.metrics import VERDICTS, Results, gate

OFFLINE_NOTE = (
    "**Offline run.** The answers come from the rule-based stand-in (`core/steps/offline.py`), "
    "which was written against this synthetic data. These numbers measure the pipeline's "
    "plumbing (retrieval, validation, verification, routing, aggregation, memo) and say nothing "
    "about a language model. Quality numbers need an online run."
)


def _fmt(value: float | None, name: str) -> str:
    if value is None:
        return "n/a"
    if name in ("pii_leakage", "award_language"):
        return f"{value:g}"
    if name.endswith("_s") or name.endswith("_usd"):
        return f"{value:g}"
    return f"{value:.3f}"


def render(
    results: Results, thresholds: dict[str, Any], meta: dict[str, Any], failures_shown: int = 10
) -> tuple[str, bool]:
    """The report text and whether every gate passed."""
    checks = gate(results, thresholds)
    passed = all(ok for _, _, ok in checks)
    lines = [
        "# TenderLens evaluation report",
        "",
        f"- Generated: {meta['generated']:%Y-%m-%d %H:%M} UTC",
        f"- Mode: {'offline (rule-based stand-in)' if meta['offline'] else 'online'}; "
        f"models: {', '.join(meta['models']) or '-'}",
        f"- Dataset: seed {meta['seed']}, {results.bids} bids in {len(meta['groups'])} tender(s): "
        f"{', '.join(meta['groups'])}",
        f"- Prompts: {', '.join(f'{k} v{v}' for k, v in sorted(meta['prompts'].items()))}",
        f"- Cache: {'on' if meta['use_cache'] else 'off'}; elapsed {meta['elapsed_s']:.0f} s",
        f"- Calls: {'batched (4 per bid)' if meta.get('batch') else 'one per requirement and criterion (13 per bid)'}",
        f"- Gate: **{'PASS' if passed else 'FAIL'}**",
        "",
    ]
    if meta["offline"]:
        lines += [OFFLINE_NOTE, ""]
    lines += ["## Metrics", "", "| Metric | Result | Required | Detail | Gate |", "|---|---|---|---|---|"]
    verdict = {name: (wanted, ok) for name, wanted, ok in checks}
    for name, metric in results.metrics.items():
        wanted, ok = verdict.get(name, ("report only", None))
        mark = "-" if ok is None else ("pass" if ok else "**FAIL**")
        detail = metric.detail or (
            f"{metric.numerator:g}/{metric.denominator:g}" if metric.denominator else ""
        )
        lines.append(f"| {name} | {_fmt(metric.value, name)} | {wanted} | {detail} | {mark} |")

    lines += ["", "## Compliance confusion matrix", "", "Rows: ground truth. Columns: pipeline verdict (NONE = no valid answer).", ""]
    cols = [*VERDICTS, "NONE"]
    lines += ["| truth \\ got | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for want in VERDICTS:
        lines.append(f"| {want} | " + " | ".join(str(results.confusion[want][c]) for c in cols) + " |")

    lines += ["", "## Also measured", ""]
    lines += [f"- {k}: {v}" for k, v in results.supplemental.items()]

    lines += ["", "## Per tender", "", "| Tender | Bids | Failure recall | False failures | Cost (USD) |", "|---|---|---|---|---|"]
    for name, row in results.per_case.items():
        recall = "n/a" if row["failure_recall"] is None else f"{row['failure_recall']:.2f}"
        lines.append(f"| {name} | {row['bids']:.0f} | {recall} | {row['false_failures']:.0f} | {row['cost_usd']:.4f} |")

    shown = results.failures[:failures_shown]
    lines += ["", f"## The {len(shown)} worst failures (of {len(results.failures)})", ""]
    if not shown:
        lines.append("None.")
    for i, f in enumerate(shown, start=1):
        lines.append(f"{i}. **{f.kind}** - {f.bid_id}: {f.what}")
        if f.evidence:
            lines.append(f"   - evidence: {f.evidence}")
    lines += ["", "Ground truth is the generator's output and is never edited to improve these numbers.", ""]
    return "\n".join(lines), passed


def stamp() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)

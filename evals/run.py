"""Evaluation runner (spec §11): run the pipeline on the synthetic dataset and score it.

    uv run tenderlens eval                       # all 8 tenders (40 bids), settings from .env
    uv run tenderlens eval --offline --groups demo,batch_1
    python -m evals.run --offline

One tender per group of five bids (the spec's scope is one tender, up to five bids). The pipeline
runs exactly as in production: same code, same prompts, cache off unless ``--use-cache``. The
exit code is non-zero if any gated metric misses its threshold (``evals/thresholds.yaml``).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from evals.generate import generate
from evals.metrics import BidObs, CaseObs, Results, compute
from evals.report import render, stamp
from tenderlens.config import Settings, get_settings
from tenderlens.core.models import DocumentRole
from tenderlens.core.pipeline import prompts_used, run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.core.steps.memo import generate_memo, render_text
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.providers import ProviderChain
from tenderlens.store import repo
from tenderlens.store.db import init_db, make_engine, session_scope

DEFAULT_DATA = Path("data/synthetic")
DEFAULT_THRESHOLDS = Path("evals/thresholds.yaml")
DEFAULT_REPORTS = Path("evals/reports")


def load_truth(data_dir: Path) -> dict[str, Any]:
    truth: dict[str, Any] = json.loads((data_dir / "ground_truth.json").read_text(encoding="utf-8"))
    return truth


def resolve_cases(truth: dict[str, Any], groups: list[str] | None) -> dict[str, list[str]]:
    """Tender name -> bid ids. Default: the eight batches (the demo set repeats batch 1 bids)."""
    names = groups or [g for g in truth["groups"] if g.startswith("batch_")]
    unknown = [g for g in names if g not in truth["groups"]]
    if unknown:
        raise SystemExit(f"unknown group(s): {', '.join(unknown)}; known: {', '.join(truth['groups'])}")
    return {g: list(truth["groups"][g]["bids"]) for g in names}


def ensure_dataset(data_dir: Path, truth: dict[str, Any], cases: dict[str, list[str]], work: Path) -> Path:
    """The folder holding the PDFs: ``data_dir`` if complete, else generate them (fixed seed)."""
    needed = {b for bids in cases.values() for b in bids}
    complete = (data_dir / truth["rfp"]["file"]).exists() and all(
        (data_dir / truth["bids"][b]["file"]).exists() for b in needed
    )
    if complete:
        return data_dir
    out = work / "synthetic"
    print(f"generating the synthetic dataset into {out} (seed {truth['seed']})", file=sys.stderr)
    generate(out, truth["seed"], only={int(b.rsplit("_", 1)[1]) for b in needed})
    return out


def _capture_prompts(sink: list[str]) -> Any:
    """Record every text handed to a model provider (the independent PII check reads these)."""
    original = ProviderChain.invoke

    def spy(self: ProviderChain, messages: Any, schema: Any, trace: Any) -> Any:
        sink.append("\n".join(str(m.content) for m in messages))
        return original(self, messages, schema, trace)

    ProviderChain.invoke = spy  # type: ignore[method-assign]
    return original


def run_cases(
    settings: Settings, root: Path, truth: dict[str, Any], cases: dict[str, list[str]]
) -> tuple[list[CaseObs], list[str]]:
    engine = make_engine(settings)
    init_db(engine)
    observed: list[CaseObs] = []
    models: list[str] = []
    try:
        for name, bids in cases.items():
            began = time.perf_counter()
            print(f"[{name}] ingesting {len(bids)} bids", file=sys.stderr)
            with session_scope(engine) as session:
                tender = repo.create_tender(session, f"eval {name}")
                tender_id = tender.id
                ingest_document(
                    session, settings, tender_id, DocumentRole.RFP,
                    (root / truth["rfp"]["file"]).read_bytes(), "rfp.pdf",
                )
                for bid in bids:
                    ingest_document(
                        session, settings, tender_id, DocumentRole.BID,
                        (root / truth["bids"][bid]["file"]).read_bytes(), f"{bid}.pdf", bid,
                    )
            prompts: list[str] = []
            original = _capture_prompts(prompts)
            try:
                print(f"[{name}] evaluating", file=sys.stderr)
                with session_scope(engine) as session:
                    summary = run_evaluation(session, settings, tender_id)
                models = summary.record.model_ids
                with session_scope(engine) as session:
                    result = generate_memo(session, settings, tender_id)
                    memo_text = render_text(result.memo)
            finally:
                ProviderChain.invoke = original  # type: ignore[method-assign]
            with session_scope(engine) as session:
                obs = {b: BidObs(b) for b in bids}
                for f in repo.list_compliance(session, tender_id):
                    obs[f.bid_id].compliance[f.item_id] = f
                for s in repo.list_scores(session, tender_id):
                    obs[s.bid_id].scores[s.criterion_id] = s
                for r in repo.list_risks(session, tender_id):
                    obs[r.bid_id].risks.append(r)
            for outcome in summary.outcomes:
                obs[outcome.bid_id].seconds = outcome.seconds
            observed.append(
                CaseObs(
                    name=name, bids=obs, prompts=prompts, memo_text=memo_text,
                    cost_usd=summary.record.cost_estimate_usd,
                    errors=[e for o in summary.outcomes for e in o.errors],
                )
            )
            print(f"[{name}] done in {time.perf_counter() - began:.0f} s", file=sys.stderr)
    finally:
        engine.dispose()
    return observed, models


def evaluate(
    settings: Settings,
    data_dir: Path,
    cases_or_groups: list[str] | dict[str, list[str]] | None,
    use_cache: bool = False,
    thresholds_path: Path = DEFAULT_THRESHOLDS,
) -> tuple[Results, dict[str, Any], dict[str, Any]]:
    """Run the pipeline over the cases; returns (results, thresholds, meta)."""
    truth = load_truth(data_dir)
    cases = (
        cases_or_groups if isinstance(cases_or_groups, dict)
        else resolve_cases(truth, cases_or_groups)
    )
    thresholds = yaml.safe_load(thresholds_path.read_text(encoding="utf-8"))
    began = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="tenderlens_eval_") as tmp:
        work = Path(tmp)
        root = ensure_dataset(data_dir, truth, cases, work)
        eval_settings = settings.model_copy(
            update={
                "data_dir": work / "var",
                "database_url": "",
                "cache_enabled": use_cache,
                "tessdata_dir": settings.resolved_tessdata_dir,
            }
        )
        observed, models = run_cases(eval_settings, root, truth, cases)
    results = compute(truth, observed, settings.price_deviation_pct)
    versions = {pid: str(load_prompt(pid).version) for pid in (*prompts_used(settings), "memo_summary")}
    meta = {
        "generated": stamp(), "offline": settings.offline, "models": models, "seed": truth["seed"],
        "groups": list(cases), "prompts": versions, "use_cache": use_cache,
        "batch": settings.batch_judgments,
        "elapsed_s": time.perf_counter() - began,
    }
    return results, thresholds, meta


def write_reports(
    results: Results, thresholds: dict[str, Any], meta: dict[str, Any], out_dir: Path
) -> tuple[Path, bool]:
    text, passed = render(results, thresholds, meta)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{meta['generated']:%Y%m%d-%H%M%S}-{'offline' if meta['offline'] else 'online'}"
    path = out_dir / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    numbers = {k: m.value for k, m in results.metrics.items()}
    (out_dir / "latest.json").write_text(
        json.dumps({"report": path.name, "offline": meta["offline"], "gate_passed": passed,
                    "metrics": numbers}, indent=2),
        encoding="utf-8",
    )
    return path, passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the TenderLens evaluation harness.")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--groups", help="comma-separated groups (default: batch_1..batch_8)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="rule-based stand-in, no network")
    mode.add_argument("--online", action="store_true", help="send tokenised text to the provider")
    parser.add_argument("--use-cache", action="store_true", help="reuse cached model answers")
    parser.add_argument(
        "--batch", action="store_true",
        help="one call per bid for all requirements and one for all criteria (4 calls per bid)",
    )
    parser.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_REPORTS)
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.offline or args.online:
        settings = settings.model_copy(update={"offline": args.offline})
    if args.batch:
        settings = settings.model_copy(update={"batch_judgments": True})
    groups = [g.strip() for g in args.groups.split(",")] if args.groups else None
    results, thresholds, meta = evaluate(
        settings, args.data, groups, args.use_cache, args.thresholds
    )
    path, passed = write_reports(results, thresholds, meta, args.out_dir)
    print(f"report: {path}")
    for name, metric in results.metrics.items():
        print(f"  {name}: {'n/a' if metric.value is None else f'{metric.value:g}'}")
    print(f"gate: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

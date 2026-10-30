"""Memo drafter (spec §6.10): a structured evaluation memo that never ranks or recommends.

The memo is assembled by code from the stored findings, risks and aggregates: compliance table,
score table (from `aggregate.py`), price comparison, risk flags and the items that still need a
human. The model only writes the short narrative summary, from facts the software calculated; its
text is checked for award language (and repaired), and if it cannot produce clean text a
template summary written by code is used and the memo says so. Everything is listed by bid id,
never ordered by score. The `.docx` export carries the audit run id in its footer.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from docx import Document as WordDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt
from pydantic import BaseModel, Field
from sqlmodel import Session

import tenderlens.core.steps.offline  # noqa: F401 - registers the offline responders
from tenderlens.config import Settings
from tenderlens.core.aggregate import BidScore, PriceStats, price_statistics, weighted_score
from tenderlens.core.errors import DataError
from tenderlens.core.models import (
    ComplianceFinding,
    CriteriaSet,
    DocumentRole,
    FindingStatus,
    RiskFlag,
    ScoreFinding,
)
from tenderlens.core.steps.schemas import MemoNarrative
from tenderlens.core.verify.award import award_language, award_language_errors
from tenderlens.llm.cache import ResponseCache
from tenderlens.llm.prompting import load_prompt
from tenderlens.llm.providers import ProviderChain, build_providers
from tenderlens.llm.runner import LlmResult, LlmRunner, SessionRecorder
from tenderlens.pii.vault import PiiVault
from tenderlens.store import audit, repo

STEP = "memo"
NOTICE = (
    "This memo was prepared with automated assistance. It does not select, order or favour any "
    "bid. Award decisions rest with the evaluation committee."
)
ORDER_NOTE = "Bids are listed in alphabetical order of bid id; the order has no meaning."
REMOVED = "[text removed: it contained award language]"
_MAX_SUMMARY_WORDS = 200


class ComplianceCell(BaseModel):
    item_id: str
    verdict: str
    needs_review: bool
    page: int | None = None


class ComplianceRow(BaseModel):
    bid_id: str
    cells: list[ComplianceCell]


class ScoreRow(BaseModel):
    bid_id: str
    scores: list[str]  # "8 / 10" per criterion, "-" if there is no valid score
    total: float
    max_total: float
    status: str  # how complete and how settled the total is


class PriceRow(BaseModel):
    bid_id: str
    price: float
    deviation_pct: float | None


class RiskRowOut(BaseModel):
    bid_id: str
    type: str
    severity: str
    source: str
    status: str
    pages: list[int]
    description: str


class ReviewItem(BaseModel):
    bid_id: str
    item: str
    reasons: list[str]


class Memo(BaseModel):
    run_id: str
    tender_id: str
    tender_name: str
    generated_at: datetime
    bid_deadline: date | None
    summary: str = ""
    summary_source: Literal["MODEL", "TEMPLATE"] = "TEMPLATE"
    bid_notes: dict[str, str] = Field(default_factory=dict)
    mandatory: list[tuple[str, str]]  # (id, name)
    weighted: list[tuple[str, str, float]]  # (id, name, weight)
    compliance: list[ComplianceRow]
    scores: list[ScoreRow]
    prices: list[PriceRow]
    price_median: float | None
    risks: list[RiskRowOut]
    review_items: list[ReviewItem]
    incomplete: list[str]  # steps that could not be completed, as visible notes
    guard_notes: list[str] = Field(default_factory=list)
    notice: str = NOTICE
    order_note: str = ORDER_NOTE


# ----------------------------------------------------------------------------- assembly
def _score_status(score: BidScore) -> str:
    parts = []
    if score.missing:
        parts.append(f"incomplete: no valid score for {', '.join(score.missing)}")
    if score.pending_review:
        parts.append(f"{len(score.pending_review)} score(s) still need review")
    return "; ".join(parts) or "all criteria scored and reviewed or accepted"


def assemble_memo(
    *,
    run_id: str,
    tender_id: str,
    tender_name: str,
    criteria: CriteriaSet,
    bid_ids: Sequence[str],
    compliance: Sequence[ComplianceFinding],
    scores: Sequence[ScoreFinding],
    risks: Sequence[RiskFlag],
    prices: dict[str, float],
    incomplete: dict[str, list[str]],
    settings: Settings,
) -> Memo:
    """Everything except the narrative. Pure: the same inputs give the same memo."""
    bids = sorted(bid_ids)
    compliance_rows = []
    review: list[ReviewItem] = []
    for bid in bids:
        cells = []
        for item in criteria.mandatory:
            finding = next(
                (f for f in compliance if f.bid_id == bid and f.item_id == item.id), None
            )
            if finding is None:
                cells.append(ComplianceCell(item_id=item.id, verdict="-", needs_review=True))
                review.append(ReviewItem(bid_id=bid, item=item.id, reasons=["no finding"]))
                continue
            pending = finding.status is FindingStatus.NEEDS_REVIEW
            cells.append(
                ComplianceCell(
                    item_id=item.id,
                    verdict=finding.verdict.value if finding.verdict else "?",
                    needs_review=pending,
                    page=finding.evidence[0].page if finding.evidence else None,
                )
            )
            if pending:
                review.append(ReviewItem(bid_id=bid, item=item.id, reasons=finding.review_reasons))
        compliance_rows.append(ComplianceRow(bid_id=bid, cells=cells))

    score_rows = []
    for bid in bids:
        agg = weighted_score(criteria, bid, scores)
        score_rows.append(
            ScoreRow(
                bid_id=bid,
                scores=[
                    f"{line.score} / {line.max_score}" if line.score is not None else "-"
                    for line in agg.lines
                ],
                total=agg.total,
                max_total=agg.max_total,
                status=_score_status(agg),
            )
        )
        for score_item in scores:
            if score_item.bid_id == bid and score_item.status is FindingStatus.NEEDS_REVIEW:
                review.append(
                    ReviewItem(
                        bid_id=bid, item=score_item.criterion_id, reasons=score_item.review_reasons
                    )
                )

    stats: PriceStats = price_statistics(prices, settings.price_deviation_pct)
    price_rows = [
        PriceRow(bid_id=b, price=prices[b], deviation_pct=stats.deviations_pct.get(b))
        for b in bids
        if b in prices
    ]

    risk_rows = []
    for risk in sorted(risks, key=lambda r: (r.bid_id, r.type.value, r.id)):
        risk_rows.append(
            RiskRowOut(
                bid_id=risk.bid_id,
                type=risk.type.value,
                severity=risk.severity.value,
                source=risk.source.value,
                status=risk.status.value,
                pages=sorted({e.page for e in risk.evidence}),
                description=risk.description,
            )
        )
        if risk.status is FindingStatus.NEEDS_REVIEW:
            review.append(
                ReviewItem(
                    bid_id=risk.bid_id,
                    item=f"risk: {risk.type.value}",
                    reasons=risk.review_reasons or ["needs review"],
                )
            )

    notes = [f"{bid}: {text}" for bid in bids for text in incomplete.get(bid, [])]
    return Memo(
        run_id=run_id,
        tender_id=tender_id,
        tender_name=tender_name,
        generated_at=datetime.now(UTC),
        bid_deadline=criteria.bid_deadline,
        mandatory=[(m.id, m.name) for m in criteria.mandatory],
        weighted=[(c.id, c.name, c.weight) for c in criteria.weighted],
        compliance=compliance_rows,
        scores=score_rows,
        prices=price_rows,
        price_median=stats.median,
        risks=risk_rows,
        review_items=sorted(review, key=lambda r: (r.bid_id, r.item)),
        incomplete=notes,
    )


# ----------------------------------------------------------------------------- narrative
def facts_text(memo: Memo) -> str:
    """The calculated facts the model is allowed to use (counts only; nothing is ordered)."""
    lines = [
        f"Bids: {', '.join(r.bid_id for r in memo.compliance)}",
        f"Mandatory requirements: {', '.join(f'{i} {n}' for i, n in memo.mandatory)}",
    ]
    for row in memo.compliance:
        counts = Counter(c.verdict for c in row.cells)
        pending = sum(c.needs_review for c in row.cells)
        lines.append(
            f"{row.bid_id}: mandatory PASS {counts.get('PASS', 0)}, FAIL {counts.get('FAIL', 0)}, "
            f"NOT_FOUND {counts.get('NOT_FOUND', 0)}, unresolved {counts.get('?', 0)}; "
            f"{pending} of {len(row.cells)} mandatory findings need review"
        )
    for srow in memo.scores:
        lines.append(
            f"{srow.bid_id}: weighted total {srow.total:g} of {srow.max_total:g} ({srow.status})"
        )
    risks = Counter((r.bid_id, r.type) for r in memo.risks)
    for (bid, kind), n in sorted(risks.items()):
        lines.append(f"{bid}: {n} risk flag(s) of type {kind}")
    lines.append(f"Items needing a human review: {len(memo.review_items)}")
    lines += [f"Not completed: {note}" for note in memo.incomplete]
    if memo.price_median is not None:
        lines.append(f"Median total price of the bids: {memo.price_median:,.0f}")
    return "\n".join(lines)


def template_summary(memo: Memo) -> str:
    """The summary written by code, used when the model's text cannot be used."""
    bids = [r.bid_id for r in memo.compliance]
    risk_kinds = sorted({r.type for r in memo.risks})
    parts = [
        f"{len(bids)} bid(s) were evaluated against {len(memo.mandatory)} mandatory requirements "
        f"and {len(memo.weighted)} weighted criteria.",
    ]
    for row in memo.compliance:
        counts = Counter(c.verdict for c in row.cells)
        parts.append(
            f"{row.bid_id}: {counts.get('PASS', 0)} pass, {counts.get('FAIL', 0)} fail, "
            f"{counts.get('NOT_FOUND', 0)} not found."
        )
    parts.append(f"{len(memo.review_items)} item(s) need a human review before the results count.")
    parts.append(
        f"{len(memo.risks)} risk flag(s) were raised"
        + (f" ({', '.join(risk_kinds)})." if risk_kinds else ".")
    )
    parts.append(
        "Scores are totals over the criteria scored so far and are not used to order bids."
    )
    return " ".join(parts)


def _narrative_errors(memo: Memo) -> Callable[[MemoNarrative], list[str]]:
    known = {r.bid_id for r in memo.compliance}

    def check(answer: MemoNarrative) -> list[str]:
        errors = award_language_errors(answer.summary, "the summary")
        if len(answer.summary.split()) > _MAX_SUMMARY_WORDS:
            errors.append(f"the summary is longer than {_MAX_SUMMARY_WORDS} words; shorten it")
        for note in answer.bid_notes:
            if note.bid_id not in known:
                errors.append(
                    f'bid_notes mentions "{note.bid_id}", which is not one of {sorted(known)}'
                )
            errors.extend(award_language_errors(note.note, f"the note for {note.bid_id}"))
        return errors

    return check


def draft_narrative(runner: LlmRunner, memo: Memo, settings: Settings) -> LlmResult[MemoNarrative]:
    """Fill ``memo.summary`` and ``memo.bid_notes``; fall back to the template if needed."""
    result = runner.run(
        load_prompt("memo_summary"),
        MemoNarrative,
        step=STEP,
        trusted={"tender_name": memo.tender_name},
        untrusted={"facts": facts_text(memo)},
        validators=[_narrative_errors(memo)],
    )
    if result.ok and result.value is not None and result.value.summary.strip():
        memo.summary, memo.summary_source = result.value.summary.strip(), "MODEL"
        memo.bid_notes = {n.bid_id: n.note.strip() for n in result.value.bid_notes}
    else:
        memo.summary, memo.summary_source = template_summary(memo), "TEMPLATE"
        memo.incomplete.append(
            "the model could not write a clean summary; a template summary written by code is "
            "used instead"
        )
    return result


def apply_guard(memo: Memo) -> Memo:
    """Last line of defence: no text in the memo may contain award language."""

    def clean(text: str, where: str) -> str:
        hits = award_language(text)
        if not hits:
            return text
        memo.guard_notes.append(
            f"{where}: removed text containing language about {', '.join(hits)}"
        )
        return REMOVED

    memo.summary = clean(memo.summary, "summary")
    memo.bid_notes = {b: clean(t, f"note for {b}") for b, t in memo.bid_notes.items()}
    for risk in memo.risks:
        risk.description = clean(risk.description, f"risk on {risk.bid_id}")
    for item in memo.review_items:
        item.reasons = [clean(r, f"review reason for {item.bid_id}") for r in item.reasons]
    memo.incomplete = [clean(n, "incomplete note") for n in memo.incomplete]
    return memo


# ----------------------------------------------------------------------------- output
def render_text(memo: Memo) -> str:
    """The whole memo as plain text (what the guard and the tests read)."""
    out = [
        f"Evaluation memo (draft) - {memo.tender_name}",
        f"Run {memo.run_id}",
        memo.notice,
        "",
        "Summary",
        memo.summary,
    ]
    out += [f"{b}: {t}" for b, t in sorted(memo.bid_notes.items())]
    out += ["", memo.order_note, "Mandatory requirements"]
    out += [f"{i} {n}" for i, n in memo.mandatory]
    out += [
        f"{r.bid_id}: "
        + ", ".join(f"{c.item_id}={c.verdict}{'*' if c.needs_review else ''}" for c in r.cells)
        for r in memo.compliance
    ]
    out += ["Scores"] + [
        f"{r.bid_id}: {', '.join(r.scores)} | total {r.total:g}/{r.max_total:g} | {r.status}"
        for r in memo.scores
    ]
    out += ["Prices"] + [f"{p.bid_id}: {p.price:,.0f} ({p.deviation_pct}%)" for p in memo.prices]
    out += ["Risks"] + [f"{r.bid_id} {r.type} {r.severity}: {r.description}" for r in memo.risks]
    out += ["Items needing review"]
    out += [f"{r.bid_id} {r.item}: {'; '.join(r.reasons)}" for r in memo.review_items]
    out += memo.incomplete + memo.guard_notes
    return "\n".join(out)


def export_docx(memo: Memo, path: Path, rehydrate: Callable[[str], str] | None = None) -> Path:
    """Write the memo as .docx with the audit run id in the footer.

    ``rehydrate`` turns PII tokens back into values: the file is an authorised local document,
    unlike anything sent to a model.
    """
    show = rehydrate or (lambda s: s)
    doc = WordDocument()
    doc.add_heading("Evaluation memo (draft)", level=0)
    doc.add_paragraph(show(memo.tender_name))
    meta = f"Audit run {memo.run_id} - generated {memo.generated_at:%Y-%m-%d %H:%M} UTC"
    if memo.bid_deadline:
        meta += f" - bid deadline {memo.bid_deadline}"
    doc.add_paragraph(meta)
    notice = doc.add_paragraph()
    notice.add_run(memo.notice).bold = True

    doc.add_heading("Summary", level=1)
    doc.add_paragraph(show(memo.summary))
    if memo.summary_source == "TEMPLATE":
        doc.add_paragraph("(Summary written by software from the calculated facts.)")
    for bid, text in sorted(memo.bid_notes.items()):
        doc.add_paragraph(f"{bid}: {show(text)}", style="List Bullet")
    doc.add_paragraph(memo.order_note).runs[0].italic = True

    def table(header: list[str], rows: list[list[str]], style: str = "Table Grid") -> None:
        t = doc.add_table(rows=1, cols=len(header))
        t.style = style
        for i, h in enumerate(header):
            cell = t.rows[0].cells[i]
            cell.text = ""
            cell.paragraphs[0].add_run(h).bold = True
        for row in rows:
            cells = t.add_row().cells
            for i, value in enumerate(row):
                cells[i].text = show(value)
        for r in t.rows:
            for c in r.cells:
                for p in c.paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(9)

    doc.add_heading("Mandatory requirements", level=1)
    table(
        ["Bid", *[f"{i} {n}" for i, n in memo.mandatory]],
        [
            [r.bid_id, *[c.verdict + ("*" if c.needs_review else "") for c in r.cells]]
            for r in memo.compliance
        ],
    )
    doc.add_paragraph(
        "* = needs a human review before it counts. NOT_FOUND means nothing was found in the "
        "whole bid; it is not the same as FAIL."
    )

    doc.add_heading("Weighted scores", level=1)
    table(
        ["Bid", *[f"{i} ({w:g}%)" for i, _, w in memo.weighted], "Total", "Status"],
        [[r.bid_id, *r.scores, f"{r.total:g} / {r.max_total:g}", r.status] for r in memo.scores],
    )
    doc.add_paragraph(
        "Totals are calculated by software from the scores and the RFP weights. They are not "
        "used to order the bids."
    )

    if memo.prices:
        doc.add_heading("Prices", level=1)
        table(
            ["Bid", "Total price", "Deviation from the median"],
            [
                [
                    p.bid_id,
                    f"{p.price:,.0f}",
                    "" if p.deviation_pct is None else f"{p.deviation_pct:+.1f}%",
                ]
                for p in memo.prices
            ],
        )

    doc.add_heading("Risk flags", level=1)
    if memo.risks:
        table(
            ["Bid", "Type", "Severity", "Source", "Pages", "Description"],
            [
                [
                    r.bid_id,
                    r.type,
                    r.severity,
                    r.source,
                    ", ".join(map(str, r.pages)),
                    r.description,
                ]
                for r in memo.risks
            ],
        )
    else:
        doc.add_paragraph("No risks were flagged.")

    doc.add_heading("Items needing review", level=1)
    if memo.review_items:
        for item in memo.review_items:
            doc.add_paragraph(
                f"{item.bid_id} {item.item}: {show('; '.join(item.reasons))}", style="List Bullet"
            )
    else:
        doc.add_paragraph("Nothing needs review.")

    for note in [*memo.incomplete, *memo.guard_notes]:
        doc.add_paragraph(f"Note: {show(note)}")

    doc.add_heading("Decision", level=1)
    final = doc.add_paragraph()
    final.add_run(memo.notice).bold = True

    footer = doc.sections[0].footer
    footer.paragraphs[
        0
    ].text = f"Audit run id: {memo.run_id} | Award decisions rest with the evaluation committee"
    footer.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def memo_json(memo: Memo) -> str:
    return json.dumps(memo.model_dump(mode="json"), ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------- service
@dataclass
class MemoResult:
    memo: Memo
    results: list[LlmResult[MemoNarrative]]


def generate_memo(
    session: Session, settings: Settings, tender_id: str, narrative: bool | None = None
) -> MemoResult:
    """Build the memo for a tender from its stored findings and its latest run.

    The narrative call goes through the same guarded runner as every other model call (PII
    tokens only, cached, audited under the latest run id). The offline stand-in is not asked to
    write prose: offline, and with ``narrative=False``, the summary is the template written by
    code.
    """
    tender = repo.get_tender(session, tender_id)
    if tender is None:
        raise DataError(f"unknown tender: {tender_id}")
    runs = repo.list_runs(session, tender_id)
    criteria = repo.latest_criteria_set(session, tender_id)
    if not runs or criteria is None:
        raise DataError(
            f"tender {tender_id} has not been evaluated yet; run `tenderlens run {tender_id}`"
        )
    latest = runs[-1]
    run_id = str(latest["run_id"])
    bids = sorted(
        b.bid_id or b.id for b in repo.list_documents(session, tender_id, DocumentRole.BID)
    )
    memo = assemble_memo(
        run_id=run_id,
        tender_id=tender_id,
        tender_name=tender.name,
        criteria=criteria,
        bid_ids=bids,
        compliance=repo.list_compliance(session, tender_id),
        scores=repo.list_scores(session, tender_id),
        risks=repo.list_risks(session, tender_id),
        prices={str(k): float(v) for k, v in dict(latest.get("prices", {})).items()},
        incomplete={
            str(b): [str(e) for e in info.get("errors", [])]
            for b, info in dict(latest.get("bids", {})).items()
        },
        settings=settings,
    )
    results: list[LlmResult[MemoNarrative]] = []
    if narrative if narrative is not None else not settings.offline:
        lock = threading.RLock()
        recorder = SessionRecorder(session, tender_id, run_id, lock)
        vault = PiiVault(session, tender_id, settings)
        runner = LlmRunner(
            settings,
            ProviderChain(build_providers(settings), settings),
            recorder=recorder,
            cache=ResponseCache(session, tender_id, lock),
            pii_guard=vault.leaks,
            tender_id=tender_id,
            run_id=run_id,
        )
        results.append(draft_narrative(runner, memo, settings))
    else:
        memo.summary, memo.summary_source = template_summary(memo), "TEMPLATE"
    apply_guard(memo)
    audit.append_event(
        session,
        tender_id,
        "memo_generated",
        {
            "run_id": run_id,
            "summary_source": memo.summary_source,
            "guard_notes": memo.guard_notes,
            "review_items": len(memo.review_items),
            "sha256": hashlib.sha256(memo_json(memo).encode("utf-8")).hexdigest(),
        },
    )
    return MemoResult(memo, results)


def export_memo(session: Session, settings: Settings, memo: Memo, path: Path) -> Path:
    """Write the .docx (PII tokens restored for the authorised reader) and audit the export."""
    vault = PiiVault(session, memo.tender_id, settings)
    written = export_docx(memo, path, rehydrate=vault.rehydrate)
    audit.append_event(
        session,
        memo.tender_id,
        "memo_exported",
        {
            "run_id": memo.run_id,
            "file": written.name,
            "sha256": hashlib.sha256(written.read_bytes()).hexdigest(),
        },
    )
    return written

"""Rule-based offline answers for the judgment steps (``TENDERLENS_OFFLINE=1``).

These stand in for the model so the whole pipeline (retrieval, prompts, validation, citation
verification, routing, audit) runs with no network and no key. They read the prompts the real
model would read and apply simple rules to the structured text of the synthetic RFP and bids.
They are plumbing, not a measurement: their accuracy says nothing about the LLM. Quality numbers
must come from an online run.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date

from langchain_core.messages import BaseMessage

from tenderlens.core.models import Verdict
from tenderlens.core.normalise import normalise
from tenderlens.core.steps.schemas import (
    BidFacts,
    BidNote,
    CitationOut,
    ComplianceAnswer,
    ComplianceBatch,
    ComplianceItem,
    CriteriaDraft,
    DocumentFact,
    MandatoryDraft,
    MemoNarrative,
    PriceLine,
    RiskAnswer,
    RiskItem,
    ScoreAnswer,
    ScoreBatch,
    ScoreItem,
    WeightedDraft,
)
from tenderlens.llm.fake import register_offline_responder

_BLOCK = r"<<<BEGIN UNTRUSTED {label} \w+>>>\n(.*)\n<<<END UNTRUSTED {label}"
_PAGE_MARK = re.compile(r"^\[Pages? (\d+)(?:-\d+)?(?: \|[^\]]*)?\]$", re.MULTILINE)
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_HEADER_LINE = re.compile(r"(FICTIONAL|^\d+ / \d+$|^Bid Submission - |^Request for Proposals - )")


def _human(messages: Sequence[BaseMessage]) -> str:
    return str(messages[1].content)


def _block(messages: Sequence[BaseMessage], label: str) -> str:
    match = re.search(_BLOCK.format(label=label), _human(messages), re.DOTALL)
    return match.group(1) if match else ""


def _pages(text: str) -> list[tuple[int, list[str]]]:
    """(page number, lines) for each ``[Page n ...]`` part of a block."""
    marks = list(_PAGE_MARK.finditer(text))
    out = []
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        lines = [ln for ln in text[mark.end() : end].split("\n") if ln.strip()]
        out.append((int(mark.group(1)), lines))
    return out


def _field(messages: Sequence[BaseMessage], label: str) -> str:
    match = re.search(rf"^{re.escape(label)}\s*(.*)$", _human(messages), re.MULTILINE)
    return match.group(1).strip() if match else ""


# ----------------------------------------------------------------------------- criteria
def _groups(lines: list[str], id_pattern: str) -> list[tuple[str, list[str]]]:
    groups: list[tuple[str, list[str]]] = []
    for line in lines:
        if re.fullmatch(id_pattern, line.strip()):
            groups.append((line.strip(), []))
        elif groups:
            groups[-1][1].append(line.strip())
    return groups


@register_offline_responder(CriteriaDraft)
def offline_criteria(messages: Sequence[BaseMessage]) -> CriteriaDraft:
    pages = _pages(_block(messages, "RFP_TEXT"))
    deadline = ""
    for _, lines in pages:
        joined = "\n".join(lines)
        found = re.search(r"Bid submission deadline\s*:?\s*(\d{4}-\d{2}-\d{2})", joined)
        if found:
            deadline = found.group(1)
    mandatory: list[MandatoryDraft] = []
    weighted: list[WeightedDraft] = []
    guidance: dict[str, str] = {}
    for number, lines in pages:
        text = "\n".join(lines)
        if "Mandatory Requirements" in text and "Evidence required" in text:
            body = lines[lines.index("Evidence required") + 1 :]
            for item_id, rows in _groups(body, r"M\d+"):
                if len(rows) >= 2:
                    mandatory.append(
                        MandatoryDraft(
                            id=item_id,
                            name=rows[-1],
                            description=" ".join(rows[:-1]),
                            source=CitationOut(quote=rows[0], page=number),
                        )
                    )
        elif "Scoring Guidance" in text:
            body = lines[lines.index("Guidance") + 1 :] if "Guidance" in lines else lines
            guidance = {i: " ".join(rows) for i, rows in _groups(body, r"[TC]\d+")}
        elif "Evaluation Criteria" in text and "Max" in text:
            body = lines[lines.index("Description") + 1 :]
            for item_id, rows in _groups(body, r"[TC]\d+"):
                numeric = [i for i, r in enumerate(rows) if re.fullmatch(r"\d+", r)]
                if len(numeric) < 2:
                    continue
                at = numeric[0]
                description = rows[at + 2 :]
                weighted.append(
                    WeightedDraft(
                        id=item_id,
                        name=" ".join(rows[:at]),
                        description=" ".join(description),
                        weight=float(rows[at]),
                        max_score=int(rows[at + 1]),
                        scoring_guidance="",
                        source=CitationOut(quote=description[0], page=number),
                    )
                )
    weighted = [w.model_copy(update={"scoring_guidance": guidance.get(w.id, "")}) for w in weighted]
    return CriteriaDraft(bid_deadline=deadline, mandatory=mandatory, weighted=weighted)


# ----------------------------------------------------------------------------- compliance
_OFFSHORE = (
    "germany",
    "ireland",
    "singapore",
    "frankfurt",
    "dublin",
    "ألمانيا",
    "المانيا",
    "أيرلندا",
    "ايرلندا",
    "سنغافورة",
)


def _iso(text: str) -> date | None:
    cleaned = text.translate(_DIGITS).replace("/", "-")
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _find_line(passages: list[tuple[int, list[str]]], pattern: str) -> tuple[int, str, str] | None:
    """First (page, line, matched text) where a line matches the pattern."""
    for page, lines in passages:
        for line in lines:
            hit = re.search(pattern, line)
            if hit:
                return page, line, hit.group(0)
    return None


def _answer(
    verdict: Verdict, evidence: list[tuple[int, str]], confidence: float, why: str
) -> ComplianceAnswer:
    return ComplianceAnswer(
        verdict=verdict,
        evidence=[CitationOut(quote=q, page=p) for p, q in evidence],
        confidence=confidence,
        rationale=why,
    )


def _document_rule(
    passages: list[tuple[int, list[str]]], number_pattern: str, deadline: date | None, what: str
) -> ComplianceAnswer:
    found = _find_line(passages, number_pattern)
    if found is None:
        return _answer(Verdict.NOT_FOUND, [], 0.8, f"No {what} was found in the bid text.")
    page, line, _ = found
    evidence = [(page, line)]
    page_lines = next(lines for p, lines in passages if p == page)
    expiry: date | None = None
    for i, current in enumerate(page_lines):
        label = re.search(r"(?:Expiry date|تاريخ الانتهاء)\s*:?\s*(.*)$", current)
        if not label:
            continue
        same_line = label.group(1).strip()
        if same_line:
            raw, date_line = same_line, current
        elif i + 1 < len(page_lines):
            raw, date_line = page_lines[i + 1].strip(), page_lines[i + 1]
        else:
            break
        expiry = _iso(raw)
        if expiry:
            evidence.append((page, date_line))
        break
    if expiry is None or deadline is None:
        why = f"A {what} is present; its expiry could not be checked."
        return _answer(Verdict.PASS, evidence, 0.6, why)
    if expiry < deadline:
        why = f"The {what} expired on {expiry}, before the deadline."
        return _answer(Verdict.FAIL, evidence, 0.9, why)
    return _answer(Verdict.PASS, evidence, 0.9, f"The {what} is valid until {expiry}.")


@register_offline_responder(ComplianceAnswer)
def offline_compliance(messages: Sequence[BaseMessage]) -> ComplianceAnswer:
    passages = _pages(_block(messages, "BID_TEXT"))
    requirement = _field(messages, "What the RFP requires:").lower()
    deadline = _iso(_field(messages, "Bid submission deadline:"))
    return _comply(passages, requirement, deadline)


_REQUIREMENT = re.compile(
    r"^Requirement (\S+): .*\nWhat the RFP requires: (.*)$", re.MULTILINE
)


@register_offline_responder(ComplianceBatch)
def offline_compliance_batch(messages: Sequence[BaseMessage]) -> ComplianceBatch:
    """Batched prompt: the same rules, one answer per listed requirement."""
    passages = _pages(_block(messages, "BID_TEXT"))
    deadline = _iso(_field(messages, "Bid submission deadline:"))
    items = [
        ComplianceItem(
            requirement_id=m.group(1),
            **_comply(passages, m.group(2).lower(), deadline).model_dump(),
        )
        for m in _REQUIREMENT.finditer(_human(messages))
    ]
    return ComplianceBatch(items=items)


def _comply(
    passages: list[tuple[int, list[str]]], requirement: str, deadline: date | None
) -> ComplianceAnswer:
    if "licence" in requirement:
        return _document_rule(passages, r"TL-\d+", deadline, "trade licence")
    if "icv" in requirement or "in-country" in requirement:
        return _document_rule(passages, r"ICV-\d+", deadline, "ICV certificate")
    if "bond" in requirement:
        wanted = re.search(r"(\d+(?:\.\d+)?)%", requirement)
        found = _find_line(
            passages, r"[0-9٠-٩]+(?:\.[0-9٠-٩]+)?%\s*(?:of the total bid price|من إجمالي سعر العرض)"
        )
        if found is None:
            return _answer(Verdict.NOT_FOUND, [], 0.8, "No bid bond was found in the bid text.")
        page, line, hit = found
        stated = float(re.match(r"[0-9٠-٩.]+", hit.translate(_DIGITS)).group(0))  # type: ignore[union-attr]
        ok = wanted is not None and stated == float(wanted.group(1))
        return _answer(
            Verdict.PASS if ok else Verdict.FAIL,
            [(page, line)],
            0.9,
            f"The bid bond is {stated:g}% of the bid price (required: {wanted.group(1) if wanted else '?'}%).",
        )
    if "hosted" in requirement or "hosting" in requirement:
        # A sentence wraps over several lines, so judge each page as a whole and quote one line.
        offshore = [normalise(w).lower() for w in _OFFSHORE]
        for page, lines in passages:
            joined = normalise(" ".join(lines)).lower()
            if "hosted" not in joined and "تستضاف" not in joined:
                continue
            for line in lines:
                if any(w in normalise(line).lower() for w in offshore):
                    why = "Data is hosted outside the UAE."
                    return _answer(Verdict.FAIL, [(page, line)], 0.9, why)
        for page, lines in passages:
            joined = normalise(" ".join(lines)).lower()
            in_uae = any(w in joined for w in ("united arab emirates", "الامارات العربيه المتحده"))
            for line in lines:
                folded = normalise(line).lower()
                if in_uae and ("hosted exclusively" in folded or "حصريا" in folded):
                    return _answer(Verdict.PASS, [(page, line)], 0.9, "Data is hosted in the UAE.")
        return _answer(Verdict.NOT_FOUND, [], 0.8, "No data-hosting statement was found.")
    return _answer(Verdict.NOT_FOUND, [], 0.5, "This requirement has no offline rule.")


# ----------------------------------------------------------------------------- scoring
_VAGUE = (
    "do our best",
    "later stage",
    "after award",
    "competitive and",
    "excellent value",
    "very important",
    "highly qualified",
    "many important",
    "standard conditions",
    "good after-sales",
    "modern artificial intelligence",
    "quickly and professionally",
    "all necessary measures",
    "many years of experience",
    "نبذل قصارى",
    "في مرحلة لاحقة",
    "بعد الترسية",
    "تنافسي",
    "قيمة ممتازة",
    "بالغ الأهمية",
    "عالي التأهيل",
    "الشروط القياسية",
    "جميع التدابير",
    "بسرعة واحترافية",
)


@register_offline_responder(ScoreAnswer)
def offline_score(messages: Sequence[BaseMessage]) -> ScoreAnswer:
    passages = _pages(_block(messages, "BID_TEXT"))
    return _score(passages, int(_field(messages, "Maximum score:") or 10))


_CRITERION = re.compile(r"^Criterion (\S+): .*\n.*\n.*\nMaximum score: (\d+)$", re.MULTILINE)


@register_offline_responder(ScoreBatch)
def offline_score_batch(messages: Sequence[BaseMessage]) -> ScoreBatch:
    """Batched prompt: the same rules, one score per listed criterion."""
    passages = _pages(_block(messages, "BID_TEXT"))
    scores = [
        ScoreItem(criterion_id=m.group(1), **_score(passages, int(m.group(2))).model_dump())
        for m in _CRITERION.finditer(_human(messages))
    ]
    return ScoreBatch(scores=scores)


def _score(passages: list[tuple[int, list[str]]], max_score: int) -> ScoreAnswer:
    candidates: list[tuple[int, int, str]] = []  # (informativeness, page, line)
    for page, lines in passages:
        for line in lines:
            if _HEADER_LINE.search(line) or len(line.split()) < 6:
                continue
            digits = len(re.findall(r"[0-9٠-٩]+", line))
            candidates.append((digits * 10 + len(line.split()), page, line))
    if not candidates:
        return ScoreAnswer(
            score=0, evidence=[], strengths=[], gaps=["not addressed"], confidence=0.7
        )
    candidates.sort(key=lambda c: (-c[0], c[1]))
    best = candidates[:2]
    text = " ".join(line for _, _, line in best)
    folded = normalise(text).lower()
    numbers = len(re.findall(r"[0-9٠-٩]+", text))
    if any(normalise(v).lower() in folded for v in _VAGUE):
        score, strengths, gaps = 3, [], ["generic claims without specifics"]
    elif numbers >= 3:
        score, strengths, gaps = 9, ["specific, measurable commitments"], []
    elif numbers >= 1:
        score, strengths, gaps = 6, ["some concrete detail"], ["limited measurable detail"]
    else:
        score, strengths, gaps = 5, [], ["no measurable figures"]
    score = min(score, max_score)
    return ScoreAnswer(
        score=score,
        evidence=[CitationOut(quote=line, page=page) for _, page, line in best],
        strengths=strengths,
        gaps=gaps,
        confidence=0.75,
    )


# ----------------------------------------------------------------------------- bid facts
_TOTAL_LABEL = re.compile(r"Total bid price|إجمالي سعر العرض")
_EXPIRY_LABEL = re.compile(r"(?:Expiry date|Valid until|تاريخ الانتهاء|ساري حتى)\s*:?\s*(.*)$")


def _num(text: str) -> float | None:
    cleaned = text.translate(_DIGITS).replace(",", "").replace("٬", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _price_rows(lines: list[str]) -> list[PriceLine]:
    rows: list[PriceLine] = []
    i = 0
    while i < len(lines):
        cells = [c.strip() for c in lines[i].split("|")]
        if len(cells) == 4 and all(_num(c) is not None for c in cells[1:]):
            q, u, t = (_num(c) for c in cells[1:])
            rows.append(
                PriceLine(
                    description=cells[0],
                    quantity=q or 0.0,
                    unit_price=u or 0.0,
                    line_total=t or 0.0,
                )
            )
            i += 1
            continue
        nxt = [_num(x) for x in lines[i + 1 : i + 4]]
        if (
            len(nxt) == 3
            and None not in nxt
            and _num(lines[i]) is None
            and not _TOTAL_LABEL.search(lines[i])
        ):
            q, u, t = nxt
            rows.append(
                PriceLine(
                    description=lines[i].strip(),
                    quantity=q or 0.0,
                    unit_price=u or 0.0,
                    line_total=t or 0.0,
                )
            )
            i += 4
            continue
        i += 1
    return rows


def _dated(
    passages: list[tuple[int, list[str]]], id_pattern: str, kind: str
) -> DocumentFact | None:
    found = _find_line(passages, id_pattern)
    if found is None:
        return None
    page = found[0]
    lines = next(ln for p, ln in passages if p == page)
    for i, current in enumerate(lines):
        label = _EXPIRY_LABEL.search(current)
        if not label:
            continue
        same = label.group(1).strip()
        raw, quote = (
            (same, current)
            if same
            else ((lines[i + 1], lines[i + 1]) if i + 1 < len(lines) else ("", ""))
        )
        found_date = _iso(raw.strip())
        if found_date:
            return DocumentFact(
                kind=kind, expiry_date=found_date.isoformat(), quote=quote.strip(), page=page
            )
    return None


@register_offline_responder(BidFacts)
def offline_bid_facts(messages: Sequence[BaseMessage]) -> BidFacts:
    passages = _pages(_block(messages, "BID_TEXT"))
    facts = BidFacts(currency="AED", price_page=0)
    for page, lines in passages:
        label_at = next((i for i, ln in enumerate(lines) if _TOTAL_LABEL.search(ln)), None)
        if label_at is None:
            continue
        rows = _price_rows(lines)
        if not rows:
            continue
        label = lines[label_at]
        cells = [c.strip() for c in label.split("|")]
        total = _num(cells[-1]) if len(cells) > 1 else None
        if total is None and label_at + 1 < len(lines):
            total = _num(lines[label_at + 1])
        facts = BidFacts(
            currency="AED",
            price_page=page,
            price_lines=rows,
            stated_total=total,
            total_quote=cells[0] if total is not None else "",
        )
        break
    documents = [
        _dated(passages, r"TL-\d+", "TRADE_LICENCE"),
        _dated(passages, r"ICV-\d+", "ICV_CERTIFICATE"),
        _dated(passages, r"BG-\d+", "BID_BOND"),
    ]
    facts.documents = [d for d in documents if d is not None]
    return facts


# ----------------------------------------------------------------------------- risk review
_WEEKS = re.compile(r"([0-9٠-٩]+)\s*(?:weeks|أسبوع\w*)")
_HEDGES = (
    "will endeavour",
    "as far as practicable",
    "where feasible",
    "subject to availability",
    "سنسعى",
    "قدر المستطاع",
    "قدر الإمكان",
    "حيثما أمكن",
)


@register_offline_responder(RiskAnswer)
def offline_risk(messages: Sequence[BaseMessage]) -> RiskAnswer:
    passages = _pages(_block(messages, "BID_TEXT"))
    risks: list[RiskItem] = []
    seen: dict[str, tuple[int, str]] = {}
    for page, lines in passages:
        for hit in _WEEKS.finditer(" ".join(lines)):
            seen.setdefault(hit.group(1).translate(_DIGITS), (page, hit.group(0)))
    if len(seen) >= 2:
        first, second = list(seen.values())[:2]
        risks.append(
            RiskItem(
                type="CONTRADICTION",
                severity="MEDIUM",
                description="The bid states two different durations for the same delivery period.",
                evidence=[CitationOut(quote=q, page=p) for p, q in (first, second)],
            )
        )
    for page, lines in passages:
        joined = " ".join(lines)
        for sentence in re.split(r"(?<=[.۔])\s+", joined):
            if (
                any(normalise(h) in normalise(sentence) for h in _HEDGES)
                and len(sentence.split()) >= 5
            ):
                risks.append(
                    RiskItem(
                        type="VAGUE_COMMITMENT",
                        severity="MEDIUM",
                        description="A commitment on a mandatory requirement is hedged.",
                        evidence=[CitationOut(quote=sentence.strip(), page=page)],
                    )
                )
                break
    return RiskAnswer(risks=risks[:6])


# ----------------------------------------------------------------------------- memo summary
@register_offline_responder(MemoNarrative)
def offline_memo(messages: Sequence[BaseMessage]) -> MemoNarrative:
    facts = [ln.strip() for ln in _block(messages, "FACTS").split("\n") if ln.strip()]
    bids = next((ln.split(":", 1)[1].strip() for ln in facts if ln.startswith("Bids:")), "")
    pending = next(
        (ln.split(":", 1)[1].strip() for ln in facts if ln.startswith("Items needing")), "0"
    )
    summary = f"The evaluated bids are {bids}. {pending} item(s) need a human review before results count."
    notes = []
    for bid in [b.strip() for b in bids.split(",") if b.strip()]:
        own = [ln[len(bid) + 1 :].strip() for ln in facts if ln.startswith(f"{bid}:")]
        if own:
            notes.append(BidNote(bid_id=bid, note="; ".join(own[:3]) + "."))
    return MemoNarrative(summary=summary, bid_notes=notes)

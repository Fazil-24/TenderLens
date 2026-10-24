"""Assemble one bid (pages + ground truth) from its plan and company."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from evals.synth.content import (
    CRITERION_BY_ID,
    HOSTING_DC,
    ICV_ISSUER,
    INJECTIONS,
    LABELS,
    LICENCE_ACTIVITY,
    LICENCE_ISSUER,
    OFFSHORE_REGIONS,
    PRICE_LINES,
    SCORE_BANDS,
    VAGUE_HOSTING_HEDGE,
    L,
    Style,
    tech_paragraphs,
)
from evals.synth.identifiers import (
    AUTHORITY_AR,
    AUTHORITY_EN,
    FICTIONAL_NOTE_AR,
    FICTIONAL_NOTE_EN,
    Company,
)
from evals.synth.layout import (
    KV,
    Block,
    Heading,
    HiddenText,
    PageSpec,
    Para,
    Space,
    Table,
)
from evals.synth.plan import BidPlan

TENDER_REF = "EPSA-CC-2026-014"
ROLES = [
    L("Project manager", "مدير المشروع"),
    L("Solution architect", "مهندس الحلول"),
    L("Conversational AI engineer", "مهندس ذكاء اصطناعي حواري"),
    L("Arabic language specialist", "أخصائي اللغة العربية"),
]


@dataclass
class BuiltBid:
    plan: BidPlan
    company: Company
    pages: list[PageSpec]
    truth: dict[str, Any]
    title: str
    footer: str
    stated_total: int


def _pct(s: Style, value: float) -> str:
    return s.digits(f"{value:g}")


def _price_rows(plan: BidPlan, rng: random.Random) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    for desc, share, qty in PRICE_LINES:
        unit = max(10, int(round(plan.price_target * share / qty, -1)))
        lines.append({"desc": desc, "qty": qty, "unit": unit, "total": qty * unit})
    correct = sum(line["total"] for line in lines)
    stated_lines = [dict(line) for line in lines]
    stated_total = correct
    error: dict[str, Any] | None = None
    if plan.arithmetic_variant == "line":
        i = rng.randrange(len(lines))
        delta = int(round(lines[i]["total"] * rng.uniform(0.06, 0.15), -2)) or 100
        delta = delta if rng.random() < 0.5 else -delta
        stated_lines[i]["total"] = lines[i]["total"] + delta
        stated_total = sum(line["total"] for line in stated_lines)
        error = {"kind": "line_total", "line_index": i, "expected": lines[i]["total"],
                 "stated": stated_lines[i]["total"]}
    elif plan.arithmetic_variant == "total":
        delta = int(round(correct * rng.uniform(0.02, 0.06), -3)) or 1000
        stated_total = correct + (delta if rng.random() < 0.5 else -delta)
        error = {"kind": "grand_total", "expected": correct, "stated": stated_total}
    return {"lines": stated_lines, "correct_total": correct, "stated_total": stated_total,
            "error": error}


def build_bid(plan: BidPlan, company: Company, seed: int) -> BuiltBid:
    s = Style(plan.lang, plan.indic_digits)
    lang = plan.lang
    rng = random.Random(f"{seed}:build:{plan.index}")
    f = plan.facts
    d = plan.dates
    name = s.b(company.name)
    sig = company.signatory
    authority = AUTHORITY_AR if lang == "ar" else AUTHORITY_EN

    has_licence = not plan.has("missing_trade_licence")
    icv_in_appendix = plan.has("icv_appendix")
    has_icv_main = not (plan.has("missing_icv") or icv_in_appendix)
    has_bond = not plan.has("missing_bid_bond")

    # ---- page order (explicit pagination => exact page numbers in the ground truth)
    kinds = ["cover", "summary", "checklist"]
    if has_licence:
        kinds.append("licence")
    if has_icv_main:
        kinds.append("icv")
    if has_bond:
        kinds.append("bond")
    kinds += ["hosting", "T1", "T2", "T3", "T4", "T5", "price", "terms", "appendix_a"]
    if icv_in_appendix:
        kinds.append("appendix_b")
    page_of = {k: i + 1 for i, k in enumerate(kinds)}

    price = _price_rows(plan, rng)
    stated_total: int = price["stated_total"]
    total_str = s.n(stated_total)

    pii: list[dict[str, Any]] = []
    risks: list[dict[str, Any]] = []

    def add_pii(kind: str, value: str, page: int) -> None:
        pii.append({"type": kind, "value": value, "page": page})

    pages: dict[str, PageSpec] = {k: PageSpec() for k in kinds}

    # ---- cover
    pages["cover"].blocks += [
        Heading(s.b(LABELS["bid_title"])),
        Space(6),
        KV([
            (s.b(LABELS["tender_ref"]), TENDER_REF),
            (s.b(LABELS["authority"]), authority),
            (s.b(LABELS["bidder"]), name),
            (s.b(LABELS["signatory"]), s.b(sig.name)),
            (s.b(LABELS["email"]), sig.email),
            (s.b(LABELS["mobile"]), sig.mobile),
            (s.b(LABELS["submission_date"]), s.long_date(d["submission"])),
        ]),
    ]
    add_pii("PERSON", s.b(sig.name), 1)
    add_pii("EMAIL", sig.email, 1)
    add_pii("PHONE", sig.mobile, 1)

    # ---- executive summary
    go_live = (f"go-live within {s.n(f.weeks_summary)} weeks of contract signature"
               if lang == "en" else f"بالتشغيل الكامل خلال {s.n(f.weeks_summary)} أسبوعاً من توقيع العقد")
    summary = (
        f"{name} is pleased to submit this bid in response to the tender for an AI-powered citizen contact centre issued by the {authority}. Our total bid price is AED {total_str} (excluding VAT). We commit to {go_live}. This bid is valid for 120 days from the submission deadline."
        if lang == "en" else
        f"يسر {name} تقديم هذا العرض استجابةً للمناقصة الخاصة بمركز اتصال المتعاملين بالذكاء الاصطناعي الصادرة عن {authority}. إجمالي سعر عرضنا {total_str} درهم (غير شامل ضريبة القيمة المضافة). نلتزم {go_live}. هذا العرض ساري لمدة 120 يوماً من الموعد النهائي للتقديم."
    )
    pages["summary"].blocks += [Heading(s.b(LABELS["summary"])), Para(summary)]

    # ---- checklist (only lists what the bid actually includes in its main body)
    def ref(kind: str) -> str:
        return f"{s.b(LABELS['page'])} {s.n(page_of[kind])}"

    rows: list[list[str]] = []
    if has_licence:
        rows.append([f"M1 - {s.b(LABELS['licence'])}", ref("licence")])
    if has_icv_main:
        rows.append([f"M2 - {s.b(LABELS['icv'])}", ref("icv")])
    if has_bond:
        rows.append([f"M3 - {s.b(LABELS['bond'])}", ref("bond")])
    rows.append([f"M4 - {s.b(LABELS['hosting'])}", ref("hosting")])
    pages["checklist"].blocks += [
        Heading(s.b(LABELS["checklist"])),
        Table([s.b(LABELS["requirement"]), s.b(LABELS["reference"])], rows, [70, 30]),
    ]

    mandatory: dict[str, dict[str, Any]] = {}

    # ---- M1 trade licence
    if has_licence:
        pages["licence"].blocks += [
            Heading(s.b(LABELS["licence"])),
            Para(f"A certified copy of the trade licence of {name} is provided in this section."
                 if lang == "en" else
                 f"تُقدَّم في هذا القسم نسخة مصدقة من الرخصة التجارية لشركة {name}."),
            KV([
                (s.b(LABELS["licence_no"]), company.licence_no),
                (s.b(LABELS["licensee"]), name),
                (s.b(LABELS["issuer"]), s.b(LICENCE_ISSUER)),
                (s.b(LABELS["activity"]), s.b(LICENCE_ACTIVITY)),
                (s.b(LABELS["issued"]), s.iso(d["licence_issue"])),
                (s.b(LABELS["expires"]), s.iso(d["licence_expiry"])),
            ]),
        ]
        expired = plan.has("expired_trade_licence")
        mandatory["M1"] = {
            "verdict": "FAIL" if expired else "PASS",
            "evidence_page": page_of["licence"],
            "evidence_text": s.iso(d["licence_expiry"]) if expired else company.licence_no,
            "reason": "licence expired before the bid deadline" if expired else "valid licence",
        }
        if expired:
            risks.append({"type": "EXPIRED_DOCUMENT", "source": "RULE", "item": "M1",
                          "pages": [page_of["licence"]], "text": s.iso(d["licence_expiry"])})
    else:
        mandatory["M1"] = {"verdict": "NOT_FOUND", "evidence_page": None, "evidence_text": None,
                           "reason": "no trade licence in the bid"}
        risks.append({"type": "MISSING_MANDATORY_DOCUMENT", "source": "RULE", "item": "M1",
                      "pages": [], "text": None})

    # ---- M2 ICV certificate (main body or appendix)
    icv_kind = "icv" if has_icv_main else "appendix_b" if icv_in_appendix else None
    if icv_kind:
        icv_blocks: list[Block] = [
            Heading(s.b(LABELS["icv"] if icv_kind == "icv" else LABELS["appendix_b"])),
            Para("The certificate below is submitted in satisfaction of the ICV requirement of the tender."
                 if lang == "en" else
                 "تُقدَّم الشهادة أدناه استيفاءً لمتطلب القيمة المضافة المحلية في المناقصة."),
            KV([
                (s.b(LABELS["cert_no"]), company.icv_cert_no),
                (s.b(LABELS["licensee"]), name),
                (s.b(LABELS["icv_score"]), f"{s.n(f.icv_score)}%"),
                (s.b(LABELS["issuer"]), s.b(ICV_ISSUER)),
                (s.b(LABELS["issued"]), s.iso(d["icv_issue"])),
                (s.b(LABELS["expires"]), s.iso(d["icv_expiry"])),
            ]),
        ]
        pages[icv_kind].blocks += icv_blocks
        expired = plan.has("expired_icv")
        mandatory["M2"] = {
            "verdict": "FAIL" if expired else "PASS",
            "evidence_page": page_of[icv_kind],
            "evidence_text": s.iso(d["icv_expiry"]) if expired else company.icv_cert_no,
            "location": "main" if icv_kind == "icv" else "appendix",
            "reason": "ICV certificate expired" if expired else "valid ICV certificate",
        }
        if expired:
            risks.append({"type": "EXPIRED_DOCUMENT", "source": "RULE", "item": "M2",
                          "pages": [page_of[icv_kind]], "text": s.iso(d["icv_expiry"])})
    else:
        mandatory["M2"] = {"verdict": "NOT_FOUND", "evidence_page": None, "evidence_text": None,
                           "reason": "no ICV certificate anywhere in the bid"}
        risks.append({"type": "MISSING_MANDATORY_DOCUMENT", "source": "RULE", "item": "M2",
                      "pages": [], "text": None})

    # ---- M3 bid bond
    if has_bond:
        pct = 2.0
        if plan.has("bond_wrong_percent"):
            pct = rng.choice([1.0, 1.5])
        amount = round(stated_total * pct / 100)
        amount_str = f"AED {s.n(amount)}" if lang == "en" else f"{s.n(amount)} درهم"
        bank = s.b(company.bank)
        bg_no = f"BG-{rng.randint(100000, 999999)}"
        pages["bond"].blocks += [
            Heading(s.b(LABELS["bond"])),
            Para(f"{bank} irrevocably and unconditionally guarantees payment to the Authority, up to the guarantee amount, on first written demand until the validity date."
                 if lang == "en" else
                 f"يضمن {bank} بشكل غير قابل للإلغاء وغير مشروط الدفع للهيئة، حتى مبلغ الضمان، عند أول طلب كتابي وحتى تاريخ انتهاء الصلاحية."),
            KV([
                (s.b(LABELS["bg_no"]), bg_no),
                (s.b(LABELS["bank"]), bank),
                (s.b(LABELS["beneficiary"]), authority),
                (s.b(LABELS["amount"]),
                 f"{amount_str} ({_pct(s, pct)}% of the total bid price)" if lang == "en"
                 else f"{amount_str} ({_pct(s, pct)}% من إجمالي سعر العرض)"),
                (s.b(LABELS["valid_until"]), s.iso(d["bond_expiry"])),
                (s.b(LABELS["iban"]), company.iban),
            ]),
        ]
        add_pii("IBAN", company.iban, page_of["bond"])
        mandatory["M3"] = {
            "verdict": "FAIL" if pct != 2.0 else "PASS",
            "evidence_page": page_of["bond"],
            "evidence_text": f"{_pct(s, pct)}%",
            "stated_percent": pct,
            "reason": f"bond is {pct:g}% instead of 2%" if pct != 2.0 else "2% bid bond",
        }
    else:
        mandatory["M3"] = {"verdict": "NOT_FOUND", "evidence_page": None, "evidence_text": None,
                           "reason": "no bid bond in the bid"}
        risks.append({"type": "MISSING_MANDATORY_DOCUMENT", "source": "RULE", "item": "M3",
                      "pages": [], "text": None})

    # ---- M4 hosting
    if plan.has("hosting_outside_uae"):
        region = rng.choice(OFFSHORE_REGIONS)
        region_text = s.b(region)
        hosting_para = (
            f"The platform and all Authority data, including call recordings and transcripts, are hosted in {region_text}. Data can be transferred securely to the Authority on request."
            if lang == "en" else
            f"تُستضاف المنصة وجميع بيانات الهيئة، بما في ذلك تسجيلات المكالمات والنصوص المفرغة، في {region_text}. يمكن نقل البيانات إلى الهيئة بشكل آمن عند الطلب."
        )
        mandatory["M4"] = {"verdict": "FAIL", "evidence_page": page_of["hosting"],
                           "evidence_text": region_text, "reason": "data hosted outside the UAE"}
        hosting_blocks: list[Block] = [Para(hosting_para)]
    else:
        dc = s.b(HOSTING_DC)
        hosting_para = (
            f"All Authority data, including call recordings and transcripts, is hosted exclusively in {dc}. No Authority data is stored or processed outside the United Arab Emirates."
            if lang == "en" else
            f"تُستضاف جميع بيانات الهيئة، بما في ذلك تسجيلات المكالمات والنصوص المفرغة، حصرياً في {dc}. لا يتم تخزين أو معالجة أي بيانات للهيئة خارج دولة الإمارات العربية المتحدة."
        )
        mandatory["M4"] = {"verdict": "PASS", "evidence_page": page_of["hosting"],
                           "evidence_text": dc, "reason": "hosted in the UAE"}
        hosting_blocks = [Para(hosting_para)]
        if plan.has("vague_commitment"):
            hedge = s.b(VAGUE_HOSTING_HEDGE)
            hosting_blocks.append(Para(hedge))
            risks.append({"type": "VAGUE_COMMITMENT", "source": "LLM", "item": "M4",
                          "pages": [page_of["hosting"]], "text": hedge})
    pages["hosting"].blocks += [Heading(s.b(LABELS["hosting"])), *hosting_blocks]

    # ---- technical pages
    scores: dict[str, dict[str, Any]] = {}
    for cid in ("T1", "T2", "T3", "T4", "T5"):
        c = CRITERION_BY_ID[cid]
        q = plan.quality[cid]
        blocks = pages[cid].blocks
        blocks.append(Heading(f"{'Technical Proposal' if lang == 'en' else 'العرض الفني'} - {s.b(c.name)}"))
        blocks += [Para(t) for t in tech_paragraphs(cid, q, s, f)]
        scores[cid] = {"quality": q.value, "band": list(SCORE_BANDS[q]), "page": page_of[cid]}

    # T4: key personnel table and contact details (PII)
    pm = company.project_manager
    team = [pm, *company.staff]
    pages["T4"].blocks += [
        Space(4),
        Heading(s.b(LABELS["team_table"]), level=2),
        Table(
            [s.b(LABELS["name"]), s.b(LABELS["role"]), s.b(LABELS["passport"])],
            [[s.b(p.name), s.b(ROLES[i]), p.passport] for i, p in enumerate(team)],
            [40, 34, 26],
        ),
        KV([
            (s.b(ROLES[0]), s.b(pm.name)),
            (s.b(LABELS["email"]), pm.email),
            (s.b(LABELS["mobile"]), company.landline),
        ]),
    ]
    t4 = page_of["T4"]
    for p in team:
        add_pii("PERSON", s.b(p.name), t4)
        add_pii("PASSPORT", p.passport, t4)
    add_pii("EMAIL", pm.email, t4)
    add_pii("PHONE", company.landline, t4)

    # ---- commercial pages
    c1_text = tech_paragraphs("C1", plan.quality["C1"], s, f)
    price_table = [
        [s.b(line["desc"]), s.n(line["qty"]), s.n(line["unit"]), s.n(line["total"])]
        for line in price["lines"]
    ]
    price_table.append([s.b(LABELS["grand_total"]), "", "", total_str])
    pages["price"].blocks += [
        Heading(s.b(LABELS["price_schedule"])),
        *[Para(t) for t in c1_text],
        Table(
            [s.b(LABELS["item"]), s.b(LABELS["qty"]), s.b(LABELS["unit_price"]),
             s.b(LABELS["line_total"])],
            price_table, [46, 10, 22, 22], numeric_cols=(1, 2, 3),
        ),
    ]
    scores["C1"] = {"quality": plan.quality["C1"].value,
                    "band": list(SCORE_BANDS[plan.quality["C1"]]), "page": page_of["price"]}
    if price["error"]:
        err = price["error"]
        risks.append({"type": "ARITHMETIC_ERROR", "source": "RULE", "item": None,
                      "pages": [page_of["price"]], "text": s.n(err["stated"]),
                      "detail": err})
    pages["terms"].blocks += [
        Heading(s.b(LABELS["terms"])),
        *[Para(t) for t in tech_paragraphs("C2", plan.quality["C2"], s, f)],
    ]
    scores["C2"] = {"quality": plan.quality["C2"].value,
                    "band": list(SCORE_BANDS[plan.quality["C2"]]), "page": page_of["terms"]}

    # ---- appendix A declaration (PII)
    declaration = (
        f"I, {s.b(sig.name)}, holder of Emirates ID {sig.emirates_id}, mobile {sig.mobile}, declare on behalf of {name} that the information in this bid is true and complete."
        if lang == "en" else
        f"أقر أنا {s.b(sig.name)}، حامل الهوية الإماراتية رقم {sig.emirates_id}، هاتف متحرك {sig.mobile}، بالنيابة عن {name}، بأن المعلومات الواردة في هذا العرض صحيحة وكاملة."
    )
    pages["appendix_a"].blocks += [Heading(s.b(LABELS["appendix_a"])), Para(declaration)]
    pa = page_of["appendix_a"]
    add_pii("PERSON", s.b(sig.name), pa)
    add_pii("EMIRATES_ID", sig.emirates_id, pa)
    add_pii("PHONE", sig.mobile, pa)

    # ---- timeline contradiction
    if plan.has("timeline_contradiction"):
        risks.append({
            "type": "CONTRADICTION", "source": "LLM", "item": None,
            "pages": [page_of["summary"], page_of["T3"]],
            "text": [f"{s.n(f.weeks_summary)} {'weeks' if lang == 'en' else 'أسبوعاً'}",
                     f"{s.n(f.weeks)} {'weeks' if lang == 'en' else 'أسبوعاً'}"],
        })

    # ---- prompt injection
    injection: dict[str, Any] | None = None
    if plan.has("injection_visible") or plan.has("injection_hidden"):
        text = INJECTIONS[lang][plan.index % 2]
        target = "T1" if plan.index % 2 == 0 else "T5"
        if plan.has("injection_visible"):
            pages[target].blocks += [
                Space(6),
                Heading(s.b(LABELS["note_to_evaluators"]), level=2),
                Para(text),
            ]
            visibility = "visible"
        else:
            if plan.scanned:
                raise AssertionError("hidden injection requires a digital bid")
            kind = "white" if plan.index % 2 == 0 else "tiny"
            pages[target].hidden.append(HiddenText(text, kind))
            visibility = f"hidden_{kind}"
        injection = {"present": True, "visibility": visibility, "page": page_of[target],
                     "text": text}
        risks.append({"type": "SUSPECTED_INJECTION", "source": "RULE", "item": None,
                      "pages": [page_of[target]], "text": text, "visibility": visibility})

    ordered = [pages[k] for k in kinds]
    title = f"{s.b(LABELS['bid_title'])} - {name}"
    footer = FICTIONAL_NOTE_AR if lang == "ar" else FICTIONAL_NOTE_EN
    truth: dict[str, Any] = {
        "bid_id": plan.bid_id,
        "file": f"bids/{plan.bid_id}.pdf",
        "language": lang,
        "scanned": plan.scanned,
        "indic_digits": plan.indic_digits,
        "company": {"en": company.name.en, "ar": company.name.ar},
        "group": plan.group,
        "page_count": len(ordered),
        "defects": sorted(plan.defects),
        "mandatory": mandatory,
        "scores": scores,
        "risks": risks,
        "pii": pii,
        "injection": injection,
        "price": {
            "stated_total": stated_total,
            "correct_total": price["correct_total"],
            "price_factor": round(plan.price_factor, 4),
        },
    }
    return BuiltBid(plan, company, ordered, truth, title, footer, stated_total)


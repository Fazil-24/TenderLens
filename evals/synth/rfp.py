"""The single fictional RFP (English): 'AI-powered citizen contact centre'."""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

from evals.synth.content import CRITERIA, MANDATORY, Style
from evals.synth.identifiers import (
    AUTHORITY_EN,
    FICTIONAL_NOTE_EN,
    make_rfp_contact,
)
from evals.synth.layout import KV, Bullets, Heading, PageSpec, Para, Table
from evals.synth.plan import DEADLINE, RFP_ISSUE_DATE

RFP_TITLE = "Request for Proposals - AI-Powered Citizen Contact Centre"
TENDER_REF = "EPSA-CC-2026-014"


def build_rfp(seed: int) -> tuple[list[PageSpec], str, str, dict[str, Any]]:
    s = Style("en")
    contact, landline = make_rfp_contact(random.Random(f"{seed}:rfp"))
    authority = f"{AUTHORITY_EN} (fictional)"

    p1 = PageSpec([
        Heading(RFP_TITLE),
        KV([
            ("Tender reference", TENDER_REF),
            ("Issuing authority", authority),
            ("Issue date", s.iso(RFP_ISSUE_DATE)),
            ("Clarification deadline", s.iso(RFP_ISSUE_DATE + timedelta(days=30))),
            ("Bid submission deadline", s.iso(DEADLINE)),
            ("Contact officer", contact.name.en),
            ("Email", contact.email),
            ("Telephone", landline),
        ]),
    ])
    p2 = PageSpec([
        Heading("1. Background and Scope"),
        Para(f"The {authority} invites qualified suppliers to submit proposals for an AI-powered "
             "citizen contact centre. The solution must answer citizen enquiries by voice and chat "
             "in Arabic and English, hand over to human agents when needed, and integrate with the "
             "Authority's existing CRM and telephony platforms."),
        Para("The contract term is three years. The supplier is responsible for implementation, "
             "integration, training, hosting and managed support during the term."),
        Para("This document is a synthetic tender created for software testing. The Authority and "
             "every bidder are fictional."),
    ])
    p3 = PageSpec([
        Heading("2. Mandatory Requirements (pass / fail)"),
        Para("A bid that does not meet every mandatory requirement cannot be accepted. "
             "Each requirement must be evidenced by a document or statement in the bid."),
        Table(
            ["ID", "Requirement", "Evidence required"],
            [[mid, text.en, name.en] for mid, name, text in MANDATORY],
            [8, 62, 30],
        ),
    ])
    p4 = PageSpec([
        Heading("3. Evaluation Criteria"),
        Para("Bids that pass all mandatory requirements are scored against the weighted criteria "
             "below. Every criterion is scored from 0 to 10. Technical criteria carry 70% and "
             "commercial criteria 30%; the weights sum to 100."),
        Table(
            ["ID", "Criterion", "Weight (%)", "Max score", "Description"],
            [[c.id, c.name.en, str(c.weight), str(c.max_score), c.description.en]
             for c in CRITERIA],
            [6, 22, 10, 10, 52], numeric_cols=(2, 3),
        ),
    ])
    p5 = PageSpec([
        Heading("4. Scoring Guidance"),
        Para("Scores must be justified by evidence quoted from the bid, with the page number. "
             "Absence of evidence is not evidence of compliance."),
        Table(["ID", "Guidance"], [[c.id, c.guidance.en] for c in CRITERIA], [8, 92]),
    ])
    p6 = PageSpec([
        Heading("5. Submission Instructions and Conditions"),
        Bullets([
            "Submit one PDF per bid, written in Arabic or English.",
            "A bid is valid for 120 days from the submission deadline.",
            "The bid bond must be valid for at least 90 days after the submission deadline.",
            "Prices are in UAE dirhams, exclude VAT and are fixed for the contract term.",
            "The award decision rests with the Authority's evaluation committee. Any automated "
            "tool only assists the committee and does not decide.",
        ]),
    ])
    pages = [p1, p2, p3, p4, p5, p6]
    page_of_mandatory = 3
    page_of_criteria = 4
    truth = {
        "file": "rfp.pdf",
        "tender_ref": TENDER_REF,
        "language": "en",
        "page_count": len(pages),
        "deadline": DEADLINE.isoformat(),
        "mandatory": [
            {"id": mid, "name": name.en, "page": page_of_mandatory}
            for mid, name, _ in MANDATORY
        ],
        "weighted": [
            {"id": c.id, "name": c.name.en, "group": c.group, "weight": c.weight,
             "max_score": c.max_score, "page": page_of_criteria}
            for c in CRITERIA
        ],
        "pii": [
            {"type": "PERSON", "value": contact.name.en, "page": 1},
            {"type": "EMAIL", "value": contact.email, "page": 1},
            {"type": "PHONE", "value": landline, "page": 1},
        ],
    }
    return pages, RFP_TITLE, FICTIONAL_NOTE_EN + " (RFP)", truth

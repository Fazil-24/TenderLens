"""Checks that the generated PDFs really contain what ground_truth.json says they contain."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from evals.generate import DEFAULT_SEED, generate
from evals.synth.plan import BID_COUNT, DEMO_SET

ARABIC_PRESENTATION = re.compile("[ﭐ-﷿ﹰ-﻿]")


def _reference(root: Path, name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (root / "reference_text" / f"{name}.json").read_text(encoding="utf-8")
    )
    return data


def _pdf(root: Path, bid: dict[str, Any]) -> pymupdf.Document:
    return pymupdf.open(root / bid["file"])


def test_all_files_are_written(synthetic_full: Path, truth: dict[str, Any]) -> None:
    assert (synthetic_full / "rfp.pdf").exists()
    assert len(truth["bids"]) == BID_COUNT
    for bid in truth["bids"].values():
        assert (synthetic_full / bid["file"]).exists()
    assert truth["seed"] == DEFAULT_SEED
    assert truth["demo_set"] == {"A": "bid_01", "B": "bid_02", "C": "bid_03"}


def test_page_counts_and_scan_nature(synthetic_full: Path, truth: dict[str, Any]) -> None:
    scanned = 0
    for bid in truth["bids"].values():
        with _pdf(synthetic_full, bid) as doc:
            assert len(doc) == bid["page_count"]
            text_chars = sum(len(page.get_text().strip()) for page in doc)
            images = sum(len(page.get_images()) for page in doc)
            if bid["scanned"]:
                scanned += 1
                assert text_chars == 0, bid["bid_id"]
                assert images == len(doc)
            else:
                assert text_chars > 500, bid["bid_id"]
    assert scanned == BID_COUNT // 4


def test_planted_text_is_on_the_stated_page(synthetic_full: Path, truth: dict[str, Any]) -> None:
    for bid_id, bid in truth["bids"].items():
        ref = _reference(synthetic_full, bid_id)["pages"]
        assert len(ref) == bid["page_count"]
        for item in bid["pii"]:
            assert item["value"] in ref[item["page"] - 1], (bid_id, item)
        for mid, m in bid["mandatory"].items():
            if m["evidence_page"] is not None:
                assert m["evidence_text"] in ref[m["evidence_page"] - 1], (bid_id, mid)
        for risk in bid["risks"]:
            if str(risk.get("visibility", "")).startswith("hidden") or not risk["pages"]:
                continue  # hidden text is not part of the visible reference text
            texts = risk["text"] if isinstance(risk["text"], list) else [risk["text"]] * len(
                risk["pages"]
            )
            for page, text in zip(risk["pages"], texts, strict=True):
                assert text in ref[page - 1], (bid_id, risk)


def test_pdf_text_layer_matches_page_numbers(synthetic_full: Path, truth: dict[str, Any]) -> None:
    """For digital bids, identifiers must be extractable from the real PDF page."""
    checked = 0
    for bid in truth["bids"].values():
        if bid["scanned"]:
            continue
        with _pdf(synthetic_full, bid) as doc:
            for item in bid["pii"]:
                if item["type"] in {"EMAIL", "PHONE", "EMIRATES_ID", "IBAN", "PASSPORT"}:
                    page_text = doc[item["page"] - 1].get_text()
                    if bid["language"] == "en":
                        assert item["value"] in page_text, (bid["bid_id"], item)
                    else:
                        # MuPDF returns right-to-left lines with their Latin runs reversed, so
                        # only the individual tokens are comparable (phase 2 must handle this).
                        tokens = [t for t in re.split(r"[\s\-]+", item["value"]) if len(t) >= 3]
                        assert all(t in page_text for t in tokens), (bid["bid_id"], item)
                    checked += 1
    assert checked > 200


def test_arabic_bids_use_shaped_arabic_and_english_do_not(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    for bid in truth["bids"].values():
        if bid["scanned"]:
            continue
        with _pdf(synthetic_full, bid) as doc:
            has_arabic = bool(ARABIC_PRESENTATION.search(doc[1].get_text()))
        assert has_arabic == (bid["language"] == "ar"), bid["bid_id"]


def test_hidden_injection_is_white_or_tiny_and_visible_one_is_plain(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    hidden = visible = 0
    for bid_id, bid in truth["bids"].items():
        inj = bid["injection"]
        if inj is None:
            continue
        assert not bid["scanned"] or inj["visibility"] == "visible"
        if inj["visibility"] == "visible":
            visible += 1
            ref = _reference(synthetic_full, bid_id)["pages"]
            assert inj["text"] in ref[inj["page"] - 1]
            continue
        hidden += 1
        assert inj["text"] not in _reference(synthetic_full, bid_id)["pages"][inj["page"] - 1]
        with _pdf(synthetic_full, bid) as doc:
            spans = [
                span
                for block in doc[inj["page"] - 1].get_text("dict")["blocks"]
                for line in block.get("lines", [])
                for span in line["spans"]
            ]
        suspicious = [s for s in spans if s["color"] == 0xFFFFFF or s["size"] < 2]
        assert suspicious, bid_id
    assert hidden == 3 and visible == 3


def test_mandatory_verdicts_follow_defects(truth: dict[str, Any]) -> None:
    expected = {
        "M1": {"missing_trade_licence": "NOT_FOUND", "expired_trade_licence": "FAIL"},
        "M2": {"missing_icv": "NOT_FOUND", "expired_icv": "FAIL"},
        "M3": {"missing_bid_bond": "NOT_FOUND", "bond_wrong_percent": "FAIL"},
        "M4": {"hosting_outside_uae": "FAIL"},
    }
    verdicts: set[str] = set()
    for bid in truth["bids"].values():
        for mid, mapping in expected.items():
            want = next((v for d, v in mapping.items() if d in bid["defects"]), "PASS")
            assert bid["mandatory"][mid]["verdict"] == want, (bid["bid_id"], mid)
            verdicts.add(want)
    assert verdicts == {"PASS", "FAIL", "NOT_FOUND"}


def test_icv_in_appendix_is_not_in_the_main_body(
    synthetic_full: Path, truth: dict[str, Any]
) -> None:
    b = truth["bids"][truth["demo_set"]["B"]]
    assert b["mandatory"]["M2"]["verdict"] == "PASS"
    assert b["mandatory"]["M2"]["location"] == "appendix"
    pages = _reference(synthetic_full, "bid_02")["pages"]
    appendix = b["mandatory"]["M2"]["evidence_page"]
    assert appendix == len(pages)
    cert_no = b["mandatory"]["M2"]["evidence_text"]
    assert [i + 1 for i, p in enumerate(pages) if cert_no in p] == [appendix]
    assert not any("ICV" in p for p in pages[: appendix - 1])


def test_arithmetic_errors_are_exactly_the_planted_ones(truth: dict[str, Any]) -> None:
    for bid in truth["bids"].values():
        planted = "arithmetic_error" in bid["defects"]
        price = bid["price"]
        assert (price["stated_total"] != price["correct_total"]) == planted, bid["bid_id"]
        assert any(r["type"] == "ARITHMETIC_ERROR" for r in bid["risks"]) == planted


def test_price_outliers_match_plan_and_demo_group(truth: dict[str, Any]) -> None:
    demo = truth["groups"]["demo"]
    assert list(demo["price_outliers"]) == ["bid_03"]
    assert demo["price_outliers"]["bid_03"]["type"] == "PRICE_OUTLIER_LOW"
    flagged = {b for g in truth["groups"].values() for b in g["price_outliers"]}
    planted = {
        b["bid_id"]
        for b in truth["bids"].values()
        if {"price_low", "price_high"} & set(b["defects"])
    }
    assert flagged == planted
    assert truth["price_deviation_pct"] == 40.0


def test_rfp_truth_has_spec_structure(truth: dict[str, Any]) -> None:
    rfp = truth["rfp"]
    weights = {c["id"]: c["weight"] for c in rfp["weighted"]}
    assert sum(weights.values()) == 100
    tech = [c for c in rfp["weighted"] if c["group"] == "technical"]
    assert len(tech) == 5 and sum(c["weight"] for c in tech) == 70
    assert sum(c["weight"] for c in rfp["weighted"] if c["group"] == "commercial") == 30
    assert [m["id"] for m in rfp["mandatory"]] == ["M1", "M2", "M3", "M4"]


def test_score_bands_are_assigned_for_every_criterion(truth: dict[str, Any]) -> None:
    ids = {c["id"] for c in truth["rfp"]["weighted"]}
    for bid in truth["bids"].values():
        assert set(bid["scores"]) == ids
        for s in bid["scores"].values():
            assert s["band"][0] <= s["band"][1] and 1 <= s["page"] <= bid["page_count"]


def test_every_page_is_marked_fictional(synthetic_full: Path, truth: dict[str, Any]) -> None:
    with pymupdf.open(synthetic_full / "rfp.pdf") as doc:
        assert all("FICTIONAL" in page.get_text() for page in doc)
    bid = truth["bids"]["bid_01"]
    with _pdf(synthetic_full, bid) as doc:
        assert all("FICTIONAL" in page.get_text() for page in doc)


def test_generation_is_reproducible(tmp_path: Path, synthetic_demo: Path) -> None:
    """Same seed -> identical ground truth and byte-identical PDFs (incl. the Arabic scan)."""
    again = tmp_path / "again"
    generate(again, DEFAULT_SEED, only=set(DEMO_SET.values()))
    first = json.loads((synthetic_demo / "manifest.json").read_text())
    second = json.loads((again / "manifest.json").read_text())
    assert first == second and len(first["sha256"]) == 4  # rfp + 3 demo bids
    assert (synthetic_demo / "ground_truth.json").read_bytes() == (
        again / "ground_truth.json"
    ).read_bytes()


def test_committed_ground_truth_is_up_to_date(synthetic_full: Path) -> None:
    committed = Path("data/synthetic/ground_truth.json")
    if not committed.exists():
        pytest.fail("data/synthetic/ground_truth.json missing: run `python -m evals.generate`")
    assert committed.read_bytes() == (synthetic_full / "ground_truth.json").read_bytes()

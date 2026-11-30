"""Officer review UI (spec §13). Streamlit; every action goes through the service layer.

Run with `make ui` (`streamlit run src/tenderlens/ui/app.py`). PII tokens are restored here, for
display only; nothing shown here is ever sent to a model. The committee notice is always visible.
"""

from __future__ import annotations

import hmac
import html
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, cast

import streamlit as st
from sqlalchemy import Engine
from sqlmodel import Session

from tenderlens import demo
from tenderlens.config import Settings, get_settings
from tenderlens.core import service
from tenderlens.core.aggregate import weighted_score
from tenderlens.core.errors import TenderLensError
from tenderlens.core.models import (
    ComplianceFinding,
    DocumentRole,
    Evidence,
    FindingStatus,
    RiskFlag,
    ScoreFinding,
    Verdict,
)
from tenderlens.core.pipeline import prepare_criteria, run_evaluation
from tenderlens.core.steps.intake import ingest_document
from tenderlens.core.steps.memo import export_memo, generate_memo, render_text
from tenderlens.store import audit, repo
from tenderlens.store.db import init_db, make_engine

NOTICE = (
    "Award decisions rest with the evaluation committee. TenderLens never ranks bids or "
    "recommends an award: it shows what the bids say, with evidence, for you to approve or override."
)
PAGES = (
    "Upload", "Criteria", "Review queue", "Compliance matrix", "Scores", "Risks", "Memo",
    "Run health",
)
VERDICT_COLOURS = {"PASS": "#d7f0dd", "FAIL": "#f8d7da", "NOT_FOUND": "#fff1c9", "": "#e9ecef"}
STATUS_ICON = {
    FindingStatus.AUTO_ACCEPTED: "auto-accepted",
    FindingStatus.NEEDS_REVIEW: "NEEDS REVIEW",
    FindingStatus.APPROVED: "approved",
    FindingStatus.OVERRIDDEN: "overridden",
}


@st.cache_resource
def _engine(db_url: str) -> Engine:
    engine = make_engine(get_settings())
    init_db(engine)
    return engine


def _session() -> Session:
    return Session(_engine(get_settings().db_url))


def _show(error: Exception) -> None:
    st.error(error.message if isinstance(error, TenderLensError) else f"{type(error).__name__}: {error}")


def _settings() -> Settings:
    base = get_settings()
    return base.model_copy(update={"offline": not st.session_state.get("online", not base.offline)})


def _unlocked(settings: Settings) -> bool:
    """True when no passcode is configured or this browser session has entered it."""
    if settings.ui_passcode is None or st.session_state.get("unlocked"):
        return True
    with st.form("unlock"):
        entered = st.text_input("Passcode", type="password", key="passcode")
        submitted = st.form_submit_button("Open")
    if submitted:
        if hmac.compare_digest(entered.encode(), settings.ui_passcode.get_secret_value().encode()):
            st.session_state["unlocked"] = True
            st.rerun()
        time.sleep(1)  # slows guessing within one session
        st.error("Wrong passcode.")
    return False


def _load_demo(session: Session) -> None:
    settings = get_settings()
    root = str(Path.cwd())
    if root not in sys.path:
        sys.path.append(root)  # `evals/` lives at the repository root
    try:
        with st.status("Preparing the demo tender (a few minutes the first time)...") as status:
            demo.create_tender(session, settings, settings.data_dir / "synthetic", st.write)
            session.commit()
            status.update(label="Demo tender ready", state="complete")
    except Exception as exc:
        session.rollback()
        _show(exc)
    else:
        st.rerun()


# ----------------------------------------------------------------------------- shared widgets
def _page_view(session: Session, tender_id: str, bid_id: str, evidence: Evidence, show: Callable[[str], str]) -> None:
    """One citation: its verification status, and the page with the quote highlighted."""
    docs = [d for d in repo.list_documents(session, tender_id, DocumentRole.BID) if d.bid_id == bid_id]
    if not docs or evidence.page > len(docs[0].pages):
        st.caption(f"page {evidence.page} is not available")
        return
    page = docs[0].pages[evidence.page - 1]
    quote = show(evidence.quote)
    span = service.locate_quote(page.text, quote)
    label = f"page {evidence.page}, {evidence.verification.value.replace('_', ' ').lower()}"
    if page.flags:
        label += " - " + ", ".join(f.value.replace("_", " ").lower() for f in page.flags)
    with st.expander(f"“{quote[:90]}” ({label})"):
        text = page.text
        if span:
            body = (
                html.escape(text[: span[0]]) + "<mark>" + html.escape(text[span[0]: span[1]])
                + "</mark>" + html.escape(text[span[1]:])
            )
        else:
            body = html.escape(text)
            st.caption("The quote could not be located in the page text.")
        confidence = f", OCR confidence {page.ocr_confidence}" if page.ocr_confidence is not None else ""
        st.caption(f"{page.source.value.replace('_', ' ').lower()}{confidence}")
        st.markdown(
            f'<div dir="auto" style="white-space:pre-wrap;line-height:1.5">{body}</div>',
            unsafe_allow_html=True,
        )


def _decision_form(session: Session, item: ComplianceFinding | ScoreFinding | RiskFlag) -> None:
    """Approve, or override with a required reason (recorded in the audit trail)."""
    officer = st.session_state.get("officer", "").strip()
    approve_col, override_col = st.columns([1, 3])
    if approve_col.button("Approve", key=f"approve_{item.id}"):
        if not officer:
            st.warning("Enter your name in the sidebar first.")
        else:
            try:
                service.decide(session, get_settings(), item.id, service.Action.APPROVE, officer)
                session.commit()
            except TenderLensError as exc:
                _show(exc)
            else:
                st.rerun()
    with override_col.expander("Override"):
        if isinstance(item, ComplianceFinding):
            options = [v.value for v in Verdict if v is not item.verdict]  # a change, not a repeat
            new_value = st.selectbox("New verdict", options, key=f"val_{item.id}")
        elif isinstance(item, ScoreFinding):
            new_value = str(
                st.number_input("New score", 0, item.max_score, 0, key=f"val_{item.id}")
            )
        else:
            new_value = service.DISMISSED
            st.caption("Overriding a risk dismisses it.")
        reason = st.text_area("Reason (required)", key=f"reason_{item.id}")
        if st.button("Save override", key=f"override_{item.id}"):
            try:
                if not officer:
                    raise ValueError("Enter your name in the sidebar first.")
                service.decide(
                    session, get_settings(), item.id, service.Action.OVERRIDE, officer, reason, new_value
                )
                session.commit()
            except (TenderLensError, ValueError) as exc:
                _show(exc)
            else:
                st.rerun()


def _item_card(session: Session, tender_id: str, item: ComplianceFinding | ScoreFinding | RiskFlag) -> None:
    show = service.rehydrator(session, get_settings(), tender_id)
    status = STATUS_ICON[item.status]
    if isinstance(item, ComplianceFinding):
        verdict = item.verdict.value if item.verdict else "no answer"
        st.markdown(f"**{item.bid_id} / {item.item_id}**: {verdict} ({status}), confidence {item.confidence:.2f}")
        if item.rationale:
            st.write(show(item.rationale))
    elif isinstance(item, ScoreFinding):
        score = "no score" if item.score is None else f"{item.score} / {item.max_score}"
        st.markdown(f"**{item.bid_id} / {item.criterion_id}**: {score} ({status}), confidence {item.confidence:.2f}")
        if item.strengths:
            st.write("Strengths: " + "; ".join(show(s) for s in item.strengths))
        if item.gaps:
            st.write("Gaps: " + "; ".join(show(g) for g in item.gaps))
    else:
        st.markdown(
            f"**{item.bid_id} / {item.type.value}** ({item.severity.value.lower()}, source "
            f"{item.source.value}, {status})"
        )
        st.write(show(item.description))
    reasons = getattr(item, "review_reasons", [])
    if reasons and item.status is FindingStatus.NEEDS_REVIEW:
        st.warning("Why this needs review: " + "; ".join(show(r) for r in reasons))
    for evidence in item.evidence:
        _page_view(session, tender_id, item.bid_id, evidence, show)
    _decision_form(session, item)


# ----------------------------------------------------------------------------- pages
def page_upload(session: Session, tender_id: str) -> None:
    st.subheader("Upload")
    st.caption(
        "A scanned bid takes a minute or two (OCR). Files are checked and stored by SHA-256; "
        "uploading the same file again does nothing."
    )
    rfp = st.file_uploader("RFP (PDF)", type=["pdf"], key="rfp_file")
    bids = st.file_uploader("Bids (PDF)", type=["pdf"], accept_multiple_files=True, key="bid_files")
    if st.button("Ingest files", disabled=not (rfp or bids)):
        uploads: list[tuple[DocumentRole, Any]] = []
        if rfp:
            uploads.append((DocumentRole.RFP, rfp))
        uploads += [(DocumentRole.BID, b) for b in bids]
        with st.status("Reading documents...", expanded=True) as status:
            for role, upload in uploads:
                bid_id = None if role is DocumentRole.RFP else Path(upload.name).stem
                try:
                    _, stats = ingest_document(
                        session, get_settings(), tender_id, role, upload.getvalue(), upload.name, bid_id
                    )
                    session.commit()
                except Exception as exc:  # one bad file never blocks the others
                    session.rollback()
                    st.error(f"{upload.name}: {exc.message if isinstance(exc, TenderLensError) else exc}")
                    continue
                if stats is None:
                    st.write(f"{upload.name}: already uploaded")
                else:
                    st.write(
                        f"{upload.name}: {stats.pages} pages, {stats.ocr_pages} read by OCR "
                        f"({stats.low_confidence_pages} low confidence)"
                    )
            status.update(label="Documents read", state="complete")
    summary = service.tender_summary(session, tender_id)
    st.write(f"RFP: {', '.join(summary['rfp']) or 'none yet'}")
    st.write(f"Bids: {', '.join(summary['bids']) or 'none yet'}")

    st.divider()
    left, right = st.columns(2)
    if left.button("1. Build criteria from the RFP", disabled=not summary["rfp"]):
        with st.spinner("Reading the RFP..."):
            try:
                criteria = prepare_criteria(session, _settings(), tender_id, rebuild=True)
                session.commit()
                st.success(f"Criteria version {criteria.version} ready: edit them on the Criteria page.")
            except Exception as exc:
                session.rollback()
                _show(exc)
    if right.button("2. Run the evaluation", disabled=not (summary["rfp"] and summary["bids"])):
        steps = [f"bid {b}" for b in summary["bids"]]
        total = len(steps) + 2
        done = {"n": 0}
        bar = st.progress(0.0)
        with st.status("Evaluating...", expanded=True) as status:
            def progress(step: str, bid: str | None, state: str) -> None:
                name = {"criteria": "criteria", "bid": f"bid {bid}", "risk": "risk review"}[step]
                if state in ("done", "finished"):
                    done["n"] += 1
                    bar.progress(min(done["n"] / total, 1.0))
                st.write(f"{name}: {state}")

            try:
                result = run_evaluation(session, _settings(), tender_id, progress=progress)
                session.commit()
                for outcome in result.outcomes:
                    line = f"{outcome.bid_id}: {outcome.status}, {outcome.needs_review} item(s) need review"
                    (st.warning if outcome.errors else st.write)(line)
                    for error in outcome.errors:
                        st.caption(f"! {error}")
                status.update(label="Evaluation finished", state="complete")
            except Exception as exc:
                session.rollback()
                status.update(label="Evaluation stopped", state="error")
                _show(exc)


def page_criteria(session: Session, tender_id: str) -> None:
    st.subheader("Criteria")
    criteria = repo.latest_criteria_set(session, tender_id)
    if criteria is None:
        st.info("No criteria yet. Upload the RFP and choose 'Build criteria' on the Upload page.")
        return
    st.caption(
        f"Version {criteria.version}. Editing saves a new version; run the evaluation again "
        "afterwards. Weights must add up to 100."
    )
    mandatory = st.data_editor(
        [{"id": m.id, "name": m.name, "description": m.description} for m in criteria.mandatory],
        key=f"mandatory_{criteria.version}", disabled=["id"], hide_index=True, use_container_width=True,
    )
    weighted = st.data_editor(
        [
            {"id": c.id, "name": c.name, "weight": c.weight, "max_score": c.max_score,
             "description": c.description, "scoring_guidance": c.scoring_guidance}
            for c in criteria.weighted
        ],
        key=f"weighted_{criteria.version}", disabled=["id"], hide_index=True, use_container_width=True,
    )
    mandatory_rows = cast(list[dict[str, Any]], mandatory)
    weighted_rows = cast(list[dict[str, Any]], weighted)
    deadline = st.date_input("Bid submission deadline", criteria.bid_deadline or date.today())
    total = sum(float(r["weight"]) for r in weighted_rows)
    (st.success if abs(total - 100) < 1e-6 else st.error)(f"Weights add up to {total:g}")
    if st.button("Save as new version"):
        edits: dict[str, dict[str, Any]] = {}
        for row in [*mandatory_rows, *weighted_rows]:
            fields = {k: v for k, v in row.items() if k != "id"}
            edits[row["id"]] = fields
        try:
            saved = service.edit_criteria(
                session, tender_id, st.session_state.get("officer", ""), edits, deadline
            )
            session.commit()
        except Exception as exc:
            session.rollback()
            _show(exc)
        else:
            if saved.version == criteria.version:
                st.info("Nothing changed.")
            else:
                st.success(f"Saved as version {saved.version}. Run the evaluation again.")
                st.rerun()


def page_queue(session: Session, tender_id: str) -> None:
    st.subheader("Review queue")
    queue = service.review_queue(session, tender_id)
    if not queue:
        st.success("Nothing is waiting for review.")
        return
    st.caption(f"{len(queue)} item(s) wait for a human. Listed by kind and bid id, not by merit.")
    for entry in queue:
        found = repo.get_item(session, entry.item_id)
        if found is None:
            continue
        _, item = found
        with st.expander(f"{entry.bid_id} / {entry.label} ({entry.kind.lower()})"):
            _item_card(session, tender_id, item)


def page_matrix(session: Session, tender_id: str) -> None:
    st.subheader("Compliance matrix")
    criteria = repo.latest_criteria_set(session, tender_id)
    findings = repo.list_compliance(session, tender_id)
    if criteria is None or not findings:
        st.info("Run the evaluation first.")
        return
    bids = sorted({f.bid_id for f in findings})
    by_key = {(f.bid_id, f.item_id): f for f in findings}
    head = "".join(f"<th>{html.escape(m.id)}<br><small>{html.escape(m.name)}</small></th>" for m in criteria.mandatory)
    rows = ""
    for bid in bids:
        cells = ""
        for m in criteria.mandatory:
            f = by_key.get((bid, m.id))
            verdict = f.verdict.value if f and f.verdict else ""
            flag = " ⚠" if f and f.status is FindingStatus.NEEDS_REVIEW else ""
            edge = "2px solid #b26a00" if flag else "1px solid #ccc"
            cells += (
                f'<td style="background:{VERDICT_COLOURS[verdict]};color:#1b1b1b;border:{edge};text-align:center">'
                f"{html.escape(verdict or '?')}{flag}</td>"
            )
        rows += f"<tr><th>{html.escape(bid)}</th>{cells}</tr>"
    st.markdown(
        f'<table style="width:100%;border-collapse:collapse"><tr><th>Bid</th>{head}</tr>{rows}</table>',
        unsafe_allow_html=True,
    )
    st.caption("⚠ = needs review before it counts. NOT_FOUND means nothing was found anywhere in the bid.")
    pick_bid = st.selectbox("Open a finding: bid", bids)
    pick_item = st.selectbox("requirement", [m.id for m in criteria.mandatory])
    chosen = by_key.get((pick_bid, pick_item))
    if chosen is not None:
        _item_card(session, tender_id, chosen)


def page_scores(session: Session, tender_id: str) -> None:
    st.subheader("Scores")
    criteria = repo.latest_criteria_set(session, tender_id)
    scores = repo.list_scores(session, tender_id)
    if criteria is None or not scores:
        st.info("Run the evaluation first.")
        return
    bids = sorted({s.bid_id for s in scores})
    totals = []
    for bid in bids:
        agg = weighted_score(criteria, bid, scores)
        status = "complete" if agg.confirmed else (
            "incomplete: " + ", ".join(agg.missing) if agg.missing
            else f"{len(agg.pending_review)} score(s) still need review"
        )
        totals.append({"bid": bid, "total": f"{agg.total:g} / {agg.max_total:g}", "status": status})
    st.dataframe(totals, hide_index=True, use_container_width=True)
    st.caption("Totals are calculated by software from the scores and RFP weights. They are not used to order the bids.")
    bid = st.selectbox("Bid", bids)
    for criterion in criteria.weighted:
        item = next((s for s in scores if s.bid_id == bid and s.criterion_id == criterion.id), None)
        if item is None:
            continue
        score = "-" if item.score is None else f"{item.score}/{item.max_score}"
        with st.expander(f"{criterion.id} {criterion.name} ({criterion.weight:g}%): {score}"):
            _item_card(session, tender_id, item)


def page_risks(session: Session, tender_id: str) -> None:
    st.subheader("Risks")
    risks = repo.list_risks(session, tender_id)
    if not risks:
        st.info("No risks were flagged (or the evaluation has not run).")
        return
    for bid in sorted({r.bid_id for r in risks}):
        st.markdown(f"#### {bid}")
        for risk in sorted((r for r in risks if r.bid_id == bid), key=lambda r: (r.type.value, r.id)):
            flag = "⚠ " if risk.type.value == "SUSPECTED_INJECTION" else ""
            title = f"{flag}{risk.type.value} - {risk.severity.value.lower()} - {risk.source.value}"
            with st.expander(title, expanded=risk.type.value == "SUSPECTED_INJECTION"):
                _item_card(session, tender_id, risk)


def page_memo(session: Session, tender_id: str) -> None:
    st.subheader("Memo")
    st.caption("The memo lists bids by id, shows what needs a human, and contains no ranking.")
    if st.button("Generate memo"):
        try:
            with st.spinner("Preparing the memo..."):
                result = generate_memo(session, _settings(), tender_id)
                target = Path(tempfile.mkdtemp(prefix="tenderlens_")) / f"memo_{tender_id}.docx"
                path = export_memo(session, _settings(), result.memo, target)
                session.commit()
            st.session_state["memo_text"] = render_text(result.memo)
            st.session_state["memo_bytes"] = path.read_bytes()
            st.session_state["memo_name"] = path.name
            st.session_state["memo_run"] = result.memo.run_id
        except Exception as exc:
            session.rollback()
            _show(exc)
    if "memo_text" in st.session_state:
        st.caption(f"Run {st.session_state['memo_run']}")
        st.text(service.rehydrator(session, get_settings(), tender_id)(st.session_state["memo_text"]))
        st.download_button(
            "Download .docx", st.session_state["memo_bytes"], file_name=st.session_state["memo_name"],
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )


def page_health(session: Session, tender_id: str) -> None:
    st.subheader("Run health")
    health = service.run_health(session, tender_id)
    check = audit.verify_chain(session, tender_id)
    (st.success if check.ok else st.error)(
        f"Audit trail: {check.events} events, chain "
        + ("intact" if check.ok else f"BROKEN at event {check.broken_at_seq}")
    )
    if health.run_id is None:
        st.info("No run yet.")
        return
    st.caption(f"Run {health.run_id}; models: {', '.join(health.models)}")
    a, b, c, d = st.columns(4)
    a.metric("Needs review", f"{health.needs_review_pct}%" if health.needs_review_pct is not None else "-")
    b.metric("Cache hits", f"{health.cache_hit_rate}%" if health.cache_hit_rate is not None else "-")
    c.metric("OCR pages", health.ocr_pages, help=f"mean confidence {health.ocr_mean_confidence}")
    d.metric("Cost (est.)", f"${health.totals.get('cost_usd', 0):.4f}")
    t = health.totals
    st.write(
        f"Calls {t.get('calls', 0):g}, retries {t.get('retries', 0):g}, fallbacks "
        f"{t.get('fallbacks', 0):g}, repairs {t.get('repairs', 0):g}; tokens "
        f"{t.get('input_tokens', 0):g} in / {t.get('output_tokens', 0):g} out"
    )
    st.dataframe(
        [{"step": k, **v} for k, v in health.per_step.items()], hide_index=True, use_container_width=True
    )
    st.dataframe(
        [{"stage": k, "seconds": v} for k, v in health.seconds.items()], hide_index=True,
        use_container_width=True,
    )


RENDER: dict[str, Callable[[Session, str], None]] = {
    "Upload": page_upload, "Criteria": page_criteria, "Review queue": page_queue,
    "Compliance matrix": page_matrix, "Scores": page_scores, "Risks": page_risks,
    "Memo": page_memo, "Run health": page_health,
}


def main() -> None:
    st.set_page_config(page_title="TenderLens", layout="wide")
    st.title("TenderLens")
    st.info(NOTICE)
    settings = get_settings()
    if not _unlocked(settings):
        return
    with _session() as session:
        tenders = repo.list_tenders(session)
        with st.sidebar:
            st.text_input("Your name (recorded with every decision)", key="officer")
            st.checkbox(
                "Use the online model (sends tokenised text to the provider)",
                value=not settings.offline, key="online",
            )
            names = {t.id: f"{t.name} ({t.id})" for t in tenders}
            tender_id = cast(
                "str | None",
                st.selectbox(
                    "Tender", list(names), format_func=lambda i: names[i],
                    index=len(names) - 1 if names else None,
                ),
            )
            new_name = st.text_input("New tender name")
            if st.button("Create tender", disabled=not new_name.strip()):
                repo.create_tender(session, new_name.strip())
                session.commit()
                st.rerun()
            wants_demo = st.button(
                "Load the demo tender", key="load_demo",
                help="Three fictional bids: one clean, one with a document in an appendix, "
                "one Arabic scan.",
            )
            page = st.radio("Page", PAGES)
        if wants_demo:
            _load_demo(session)
        if tender_id is None:
            st.info("Create a tender, or load the demo tender, in the sidebar to begin.")
            return
        try:
            RENDER[page](session, tender_id)
        except TenderLensError as exc:
            _show(exc)


main()

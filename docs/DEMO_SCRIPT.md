# Demo script (5 minutes)

The 3-bid demo set, offline (no key, no network):

| Bid | What it is | What to notice |
|---|---|---|
| **A** | Clean English bid | Everything passes with nothing to review |
| **B** | English bid whose ICV certificate is only in an appendix (page 15) | The checker does not give up at the main body: it searches the whole bid and finds it |
| **C** | Arabic **scan** with an abnormally low price | OCR is imperfect, so the system says what it could not read instead of guessing |

All names, documents and numbers are fictional.

## Before you start

```bash
uv run tenderlens demo      # builds the tender, reads the three bids (C needs OCR), evaluates
make ui                     # the UI opens in the browser
```

(If Windows blocks `tenderlens.exe`, use `uv run python -m tenderlens demo` and
`uv run python -m streamlit run src/tenderlens/ui/app.py`; see the README.)

`demo` prints a tender id; the UI selects the latest tender automatically. Type your name in the
sidebar first (every decision is recorded with it).

Say up front: *"Award decisions rest with the committee. This tool never ranks bids or recommends
an award; the banner at the top is on every page."*

## Click path

**1. Upload (30 s).** The page lists the RFP and bids A, B, C. Mention that files are checked,
stored by hash and read page by page (text layer first, OCR only where needed), that uploading
the same file again does nothing, and that scanned bids take a minute or two. The two buttons
("Build criteria", "Run the evaluation") show progress per step and per bid.

**2. Criteria (30 s).** Four mandatory requirements and seven weighted criteria, read from the
RFP, each with a quote. The weights add up to 100 (the page says so and refuses to save if they
do not). Editing saves a new version and asks you to run again, so nothing changes silently.

**3. Compliance matrix (60 s).**

![Compliance matrix](img/compliance-matrix.jpg)

- A and B: all four requirements pass. C shows "⚠" on three cells: those need a human.
- Pick bid **B** and requirement **M2**: the citation opens page 15, the appendix, with the
  certificate number highlighted and its verification status ("verified").
- NOT_FOUND means nothing was found anywhere in the bid; it is not the same as FAIL.

**4. Review queue (90 s).** Six items wait: C's M1, M2, M3, a missing-document risk and two
scores. The list is by kind and bid id, never by merit.

![A citation on the scanned page](img/citation-highlight.jpg)

- Open **C / M1**. The reason is shown ("model confidence 0.60 is below the threshold 0.70"). Open
  the citation: the scanned Arabic page, the highlighted licence number, the OCR confidence
  (82.4), and the garbled expiry date that is the reason the system could not confirm the licence
  is valid. *This is the point: it knows what it did not read.*
- Click **Approve** if you are satisfied, or open **C / M3** (NOT_FOUND: "pages [13] could not be
  read reliably and may contain it").

![Override with a required reason](img/override.jpg)

- Open **Override**, choose PASS, and press **Save override** with the reason empty: it is
  refused ("an override requires a reason"). Type a reason and save. The queue drops to five and
  C / M3 reads PASS in the matrix. The decision, your name and the reason are stored and in
  the audit trail.

**5. Scores (30 s).** One total per bid, calculated by code from the scores and the RFP weights,
listed by bid id with a note that totals are not used to order bids. Open a criterion to see its
quotes and the strengths and gaps. Be candid that scores are the weakest part: in offline mode
they come from a rule-based stand-in and are often wrong (see `docs/EVALS.md`), and routing does
not catch a wrong score; the evidence is there for the officer.

**6. Risks (20 s).** Grouped by bid with the source (`RULE` is calculated by code, `LLM` is a
model's judgment, always left for the officer). In the demo set the offline run shows one risk:
C's missing bid bond, derived from the NOT_FOUND. The abnormally low price of C is **not**
flagged offline: the stand-in cannot read the price table on the scan. With a real model, and
on the digital bids in the full set, price outliers, expired documents, arithmetic errors,
contradictions and prompt injections do appear (`tenderlens eval` measures this).

**7. Memo (30 s).**

![The memo](img/memo.jpg)

Press **Generate memo**: bids by id, mandatory results with the review markers, scores with the
status of each total, prices against the median, risks, the items still waiting, and the
committee notice. **Download .docx**: the footer carries the audit run id.

**8. Run health (20 s).**

![Run health](img/run-health.jpg)

"Audit trail: N events, chain intact" is the hash-chain check. Per-step latency, tokens, retries,
fallbacks, repairs, cache hits and the share of findings needing review are here. In a terminal:

```bash
uv run tenderlens audit verify <tender id>
```

## Talking points to finish

- **Code calculates, the model judges.** Totals, weights, dates and arithmetic are code.
- **Every claim has a verified quote and a page**; otherwise it is `NEEDS_REVIEW` with a reason.
- **The system never ranks or recommends**, and a guard checks every sentence it writes.
- **Personal data never reaches the model**: it is tokenised first and restored only on screen
  and in the exported memo.
- **What is not shown here:** a real model's quality (the offline stand-in is plumbing), time saved
  (nothing was timed with real officers), and anything about real bids. See `docs/VALUE_CASE.md`
  for how those would be measured.

## If something goes wrong

- *"Tesseract language data missing"*: install Tesseract with Arabic data (README), or demo with
  bids A and B only.
- *The UI shows no tender*: run `uv run tenderlens demo` first, from the repository root.
- *You want a real model*: set a key in `.env`, `TENDERLENS_OFFLINE=0`, tick "Use the online model"
  in the sidebar. This sends tokenised text to the provider and takes minutes, not seconds.

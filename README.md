# TenderLens

A proof of concept that redesigns **government tender evaluation** with AI. It reads an RFP and up
to five bids (Arabic or English, digital or scanned PDFs), checks mandatory compliance, scores each
criterion with page-cited evidence, flags risks and drafts the evaluation memo. A procurement
officer approves or overrides every judgment.

> **Award decisions rest with the evaluation committee.** TenderLens never ranks bids and never
> recommends an award. Everything in the repository is fictional: a made-up authority, made-up
> vendors, synthetic documents.

What makes it trustworthy to review:

- **Code calculates, the model judges.** Totals, weights, price outliers, expiry checks and
  arithmetic are plain code; the model only reads and judges.
- **Every claim has a quote and a page**, checked against the page text. Anything not validly
  verified becomes `NEEDS_REVIEW` with a reason; nothing is guessed or dropped silently.
- **Bids are untrusted data.** Prompt-injection text is detected and flagged; documents only ever
  go to a model inside delimited data blocks.
- **Personal data is replaced by tokens before any model call** and restored only in the UI and the
  exported memo.
- **Every model call, retry, fallback and officer decision is in an append-only, hash-chained audit
  trail** (`tenderlens audit verify`).

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design and
[docs/DECISIONS.md](docs/DECISIONS.md) for the reason behind each choice.

## Quickstart (offline, no API key)

Needs [uv](https://docs.astral.sh/uv/) and Git. The scanned demo bid also needs Tesseract with
Arabic data (see below); the other two bids and everything else work without it.

```bash
git clone <this repository> && cd TenderLens
uv sync                      # installs a suitable Python and the dependencies
cp .env.example .env         # offline mode is the default: no network, no key
uv run tenderlens demo       # builds the 3-bid demo tender and evaluates it (about a minute and a half; longer the first time, while it writes the documents)
make ui                      # opens the officer UI; choose the demo tender
```

`demo` writes the synthetic documents on first use (fixed seed, a minute or so), reads them, runs
the whole pipeline and prints the tender id. The click path for the UI is in
[docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).

Offline mode uses a rule-based stand-in instead of a model. It exercises the whole pipeline
(retrieval, validation, citation checks, routing, risk rules, memo, audit) but says nothing about
model quality; its scores in particular are poor. To use a real model, put a key in `.env`
(`GOOGLE_API_KEY` for Gemini, or OpenAI / Ollama), set `TENDERLENS_OFFLINE=0` and run
`uv run tenderlens run <tender_id> --online`. Online runs send **tokenised** text to the provider.

**Free-tier keys:** a bid normally costs about 13 model calls, and the free Gemini tier allows about 20
requests a day per model. Add `--batch` (or `TENDERLENS_BATCH_JUDGMENTS=1`) for 4 calls per bid: the
3-bid demo needs 14 calls, and its evaluation took 104 s on a free key (reading the scan adds a minute or so). Seven bids need about 30, so
list a second model in `TENDERLENS_PROVIDER_CHAIN` (for example `["gemini:gemini-3.1-flash-lite",
"gemini:gemini-flash-latest"]`; each model has its own quota). See ADR-042.

### If Windows blocks `tenderlens.exe`

Some machines refuse to run the launcher `uv` generates ("An Application Control policy has blocked
this file", os error 4551). Run everything through Python instead; it is the same program:

```bash
uv run python -m tenderlens demo
uv run python -m streamlit run src/tenderlens/ui/app.py      # the UI (instead of `make ui`)
uv run python -m uvicorn tenderlens.api.app:create_app --factory   # the API
```

Every `uv run tenderlens ...` command in this README can be written `uv run python -m tenderlens ...`.
`make` is not installed on Windows by default; the commands behind each target are in the Makefile.

### Hosted demo

[docs/DEPLOY.md](docs/DEPLOY.md) puts the UI on Streamlit Community Cloud behind a shared passcode.

### Tesseract (for scanned bids)

| System | Install |
|---|---|
| Windows | `winget install UB-Mannheim.TesseractOCR`, then download `ara.traineddata` (tessdata_fast) into `var/tessdata` or set `TENDERLENS_TESSDATA_DIR` |
| Debian / Ubuntu | `sudo apt install tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng poppler-utils` |
| Docker | `docker build -t tenderlens .` installs them (the image has not been built or run in the environment this was developed in) |

## What it looks like

| | |
|---|---|
| ![Compliance matrix](docs/img/compliance-matrix.jpg) | ![A citation on the scanned page](docs/img/citation-highlight.jpg) |
| Bids by mandatory requirement; ⚠ marks what needs a human | A citation opens the page with the quote highlighted (a scanned Arabic page, OCR confidence shown) |
| ![Override needs a reason](docs/img/override.jpg) | ![Memo](docs/img/memo.jpg) |
| Approve, or override with a required reason | Memo preview and `.docx` export, no ranking |

## What you can do

```bash
uv run tenderlens tender create "My tender"                     # prints the tender id
uv run tenderlens ingest data/synthetic/rfp.pdf --tender <id> --role rfp
uv run tenderlens ingest data/synthetic/bids/bid_01.pdf --tender <id> --bid-id A
uv run tenderlens run <id>                                      # evaluate (--online for a real model)
uv run tenderlens report <id> -o memo.docx                      # memo for the committee
uv run tenderlens audit verify <id>                             # check the hash chain
uv run tenderlens purge <id> --yes                              # delete PII vault, files, derived data
make ui                                                         # Streamlit UI
make api                                                        # FastAPI on :8000 (docs at /docs)
```

The UI has the pages in the spec: upload, editable criteria, review queue, compliance matrix,
scores with highlighted citations, risks, memo export and run health. The API exposes
`POST /tenders`, `POST /tenders/{id}/documents`, `POST /tenders/{id}/runs`,
`GET /tenders/{id}/findings`, `POST /findings/{id}/override` (reason required) and `GET /health`.

## Tests and evaluation

```bash
make test        # pytest with coverage (about 400 tests; the OCR tests are slow)
make lint        # ruff
make typecheck   # mypy (strict on core/, llm/, pii/)
make eval        # runs all 40 synthetic bids and exits non-zero if a gate fails
```

`make eval` measures mandatory-failure recall and precision, citation verification, score
agreement, risk recall, injection resistance, PII leakage and award language against the
generator's ground truth, and writes a report to `evals/reports/`. The latest numbers and what
they mean are in [docs/EVALS.md](docs/EVALS.md). In short: the safety properties hold; the offline
stand-in fails four quality gates, as it should; **a real model has not been measured on the full
set** because the key available allows too few calls.

## Documentation

| | |
|---|---|
| [SPEC.md](SPEC.md) | The design this follows |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data flow, trust boundaries |
| [docs/DECISIONS.md](docs/DECISIONS.md) | One short decision record per choice, plus deviations from the spec |
| [docs/EVALS.md](docs/EVALS.md) | Dataset, metrics, latest results, failure modes |
| [docs/VALUE_CASE.md](docs/VALUE_CASE.md) | Baseline, metrics, shadow-mode plan, scale / redesign / stop criteria |
| [docs/PRODUCTION_PATH.md](docs/PRODUCTION_PATH.md) | What a real deployment needs; rollout gates |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | The 5-minute demo click path |
| [CLAUDE.md](CLAUDE.md) | Working notes and conventions |

## Limits of this proof of concept

One tender at a time with up to five bids, a single user, no authentication, SQLite, English
interface (the hosted demo has one shared passcode only), no integration with an e-procurement
system (see
[docs/PRODUCTION_PATH.md](docs/PRODUCTION_PATH.md)). Scores are the weakest part: a wrong score can
be auto-accepted, so officers should look at the evidence, and the eval is the way to measure it.

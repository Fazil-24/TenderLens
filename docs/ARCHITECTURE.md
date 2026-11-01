# Architecture

TenderLens reads a tender (an RFP and up to five bids, Arabic or English, digital or scanned) and
prepares what an evaluation committee needs: mandatory compliance, scores with page-cited evidence,
risk flags and a draft memo. An officer approves or overrides every judgment. The system never ranks
bids or recommends an award.

Design reasons for each choice are in [DECISIONS.md](DECISIONS.md); the numbers are in
[EVALS.md](EVALS.md).

## Components

```mermaid
flowchart LR
    subgraph Clients
        UI[Streamlit UI]
        API[FastAPI]
        CLI[CLI: tenderlens]
    end
    SVC[core/service.py<br/>decisions, criteria edits,<br/>review queue, run health]
    subgraph Pipeline [core/pipeline.py: deterministic order]
        INTAKE[intake<br/>text layer, OCR fallback,<br/>normalise, sections]
        CRIT[criteria builder]
        PAR[per bid, isolated:<br/>compliance ‖ scoring]
        VER[citation verifier<br/>+ confidence routing]
        RISK[risk reviewer]
        AGG[aggregate.py<br/>totals, weights, price stats]
        MEMO[memo drafter<br/>+ award-language guard]
    end
    subgraph Trust [Trust boundary]
        INJ[injection scanner]
        PII[PII vault<br/>tokenise / rehydrate]
        RUN[LLM runner<br/>validate, repair, cache,<br/>retry, fallback, breaker]
        LLM[(Model providers<br/>Gemini / OpenAI / Ollama /<br/>offline stand-in)]
    end
    DB[(SQLite: documents, findings,<br/>risks, overrides, runs,<br/>metrics, pii_vault)]
    AUD[(Audit trail<br/>append-only, hash-chained)]

    UI --> SVC
    API --> SVC
    CLI --> SVC
    SVC --> Pipeline
    SVC --> DB
    INTAKE --> INJ
    INTAKE --> DB
    CRIT --> PII
    PAR --> PII
    RISK --> PII
    MEMO --> PII
    PII --> RUN --> LLM
    PAR --> VER --> DB
    RISK --> AGG
    AGG --> MEMO
    RUN --> AUD
    SVC --> AUD
```

One service layer (`core/service.py`, `core/pipeline.py`, `core/steps/memo.py`) is shared by the CLI,
the API and the UI. The UI and API never talk to a model or to the database tables directly.

## Data flow

1. **Upload.** A PDF is checked (type, size, page count, not encrypted or corrupt), stored under its
   SHA-256 and extracted page by page: the text layer first, OCR only for pages with too little
   text. Every page records its source and OCR confidence; weak pages are flagged
   `LOW_CONFIDENCE`. Text is also normalised for matching (Arabic forms, digits). The injection
   scanner runs here and raises a `SUSPECTED_INJECTION` risk with the page and text.
2. **Tokenise.** Before any model call, personal data in a document is replaced by tokens
   (`<PERSON_1>`, `<EMAIL_2>`) held in a local vault. Company names, prices and technical content
   are not personal data and stay.
3. **Criteria.** A model reads the RFP into mandatory requirements and weighted criteria, each with
   a verified quote. Weights must sum to 100. The officer can edit the set; each save is a new
   version.
4. **Per bid, in isolation.** Compliance (PASS / FAIL / NOT_FOUND, with a whole-bid search before
   NOT_FOUND) and scoring (one call per criterion) run in parallel. One bid or one branch failing
   leaves its items as `NEEDS_REVIEW` with the error; the other bids continue.
5. **Verify and route.** Every quote is checked against the page text (exact, fuzzy, or unverified).
   A finding needs review if confidence is low, a quote is unverified, a cited page is weak OCR or
   suspected of injection, the answer could not be repaired, or it is a risky kind of claim on a
   scan (FAIL on OCR text, NOT_FOUND on a scanned bid).
6. **Risk review.** The model copies prices and dates; code checks expiry against the deadline,
   recomputes the price schedule and compares total prices with the median of all bids. The model
   also looks for contradictions and vague commitments. Model-found risks always wait for the
   officer.
7. **Aggregate.** Weighted totals, price statistics and arithmetic live in `aggregate.py`. Nothing
   sorts or compares bids.
8. **Memo.** Code assembles the tables (by bid id); the model writes a short summary from the
   calculated facts; an award-language guard checks all of it, with a code-written fallback. The
   `.docx` footer carries the audit run id.
9. **Review.** The officer works through the review queue, approves or overrides with a reason, and
   exports the memo. Overrides are stored and audited.

## Trust boundaries

| Boundary | What crosses | Control |
|---|---|---|
| Bid documents -> pipeline | Untrusted text (may contain instructions) | Injection scanner; text is only ever placed in delimited `BEGIN/END UNTRUSTED` data blocks in the user message, never in the system message; the system prompt tells the model to ignore instructions inside them; flagged pages route findings to review |
| Pipeline -> model provider | Prompts | PII tokenised first; the runner re-checks every outgoing message (and repair message) against the vault and refuses to send on a leak (`PiiLeakError`, fatal); only tokenised, fictional synthetic text has been sent in this proof of concept |
| Model -> pipeline | Structured answers | `with_structured_output()` into pydantic schemas; validators; a bounded repair loop; quotes verified against the document; otherwise `NEEDS_REVIEW`, never a guess |
| Pipeline -> officer | Findings, evidence | PII rehydrated in the UI and the exported `.docx` only; the stored memo, logs and audit trail hold tokens |
| Officer -> system | Approvals, overrides, edits | Officer name required; override needs a reason; every decision is a hash-chained audit event |

Secrets live in `.env` (git-ignored) as `SecretStr`; they are masked in logs and in the stored run
snapshot.

## Reliability

Errors are classified: `TransientError` (retry with backoff), `ProviderError` (fall back to the next
provider, with a per-provider circuit breaker), `ValidationFailure` (repair, at most twice),
`DataError` (fail that document, continue), `FatalError` (stop the run, audited). Rate-limit and
quota responses from providers are told apart (wait and retry vs. fall back). Responses are cached by
`(prompt_id, prompt_version, model_id, sha256(input))`; the cache is off offline and in evals.
`TENDERLENS_OFFLINE=1` runs a deterministic rule-based stand-in instead of a model.

## Storage and audit

SQLite (SQLModel) holds tenders, documents, pages, sections, criteria sets, findings, risks, overrides,
runs, the PII vault, cached answers and metrics. `audit_events` is append-only (SQLite triggers
reject update and delete) and hash-chained per tender: `hash = sha256(prev_hash + payload)`.
`tenderlens audit verify <tender>` recomputes the chain. Events cover uploads, intake results, every
model call (prompt id and version, model, input hash, tokens, attempt, cache hit), validation
failures, fallbacks, approvals, overrides with reasons, criteria edits and memo exports.
`tenderlens purge <tender>` removes the vault, files and derived data and keeps the chain.

## Where things are

| Concern | Code |
|---|---|
| Domain models, errors, config | `core/models.py`, `core/errors.py`, `config.py` |
| Pipeline and steps | `core/pipeline.py`, `core/steps/{intake,criteria,compliance,scoring,risk,memo}.py` |
| Retrieval, routing | `core/retrieval.py`, `core/routing.py` |
| Verification | `core/verify/{citations,injection,award}.py` |
| Aggregation | `core/aggregate.py` |
| Officer actions | `core/service.py` |
| LLM layer | `llm/{providers,runner,cache,fake,prompting}.py`, `llm/prompts/*.md` |
| OCR | `ocr/{base,tesseract}.py` |
| PII | `pii/{recognizers,vault}.py` |
| Storage, audit | `store/{db,repo,audit}.py` |
| Observability | `obs/{logging,tracing,metrics}.py` |
| Interfaces | `cli.py`, `api/app.py`, `ui/app.py` |
| Evaluation | `evals/{generate,run,metrics,report}.py`, `evals/thresholds.yaml` |

## Swap points

- **OCR engine:** `OCREngine` protocol in `ocr/base.py`; Tesseract is the implementation.
- **Model provider:** `llm/providers.py` builds a primary and fallback chain from `.env`
  (`provider:model` entries); a sovereign or local model is an Ollama entry.
- **Database:** SQLModel on SQLite; the URL is configuration (Postgres in
  [PRODUCTION_PATH.md](PRODUCTION_PATH.md)).

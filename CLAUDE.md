# TenderLens â€” working notes for Claude

Source of truth: `SPEC.md`. Re-read the relevant section before each phase.
POC that redesigns government tender evaluation with agentic AI. Fictional entity and vendors only.

## Working rules (from the user)
- Implement ONE phase at a time. At the end of each phase: run `ruff`, `mypy`, `pytest`, show the results,
  list every deviation from the spec with the reason, then STOP for review.
- Ask before adding any dependency not listed in the spec.
- Never invent test data outside `data/synthetic/` (test fixtures derive from the generator's output).
- Never mark a test skipped/xfail to make a phase pass. Never tune ground truth to pass evals.
- If the spec is ambiguous, ask. Record every deviation and design reason in `docs/DECISIONS.md`.

## Principles (non-negotiable, spec Â§2)
1. Deterministic pipeline; LLM only at judgment points. Code calculates (totals, weights, price outliers, thresholds).
2. Human decides. Never rank bids or recommend an award. Overrides require a reason.
3. Every claim is evidenced: quote + page, checked by the citation verifier. Unverified is never shown as fact.
4. Fail visible: anything not validly verified becomes `NEEDS_REVIEW` with a reason. Never guess or drop silently.
5. Bid documents are untrusted data. Wrap in delimited data blocks; never put document text in the system message.
6. PII is pseudonymised before any LLM call; re-hydrated only in the UI. Logs/traces hold tokenised text only.
7. Everything auditable: every model call, input hash, output, retry, fallback, override goes to the
   append-only, hash-chained audit trail.

## Stack
Python 3.11+, `uv`, pydantic v2, langchain-core LCEL (+ openai / google-genai / ollama providers), pymupdf,
pytesseract (`ara+eng`) + opencv-headless behind an `OCREngine` protocol, presidio + custom UAE recognizers,
rapidfuzz, rank-bm25, sqlmodel/SQLite, structlog, optional Langfuse, streamlit, fastapi+uvicorn,
python-docx, typer, reportlab (+ arabic-reshaper, python-bidi), pdf2image. Quality: pytest, pytest-cov, ruff, mypy.
System: tesseract-ocr (+ara, eng), poppler-utils. Provide `Dockerfile` and `Makefile`
(`setup`, `test`, `eval`, `ui`, `api`).

## Architecture
```
upload -> intake (per doc) -> criteria builder (RFP)
  -> per bid, isolated: RunnableParallel(compliance, scoring) -> citation verify -> confidence routing
  -> risk reviewer (all bids) -> deterministic aggregation -> memo drafter -> officer review -> signed memo + audit
```
Layout: `src/tenderlens/{config.py, core/{models,errors,pipeline,aggregate}.py, core/steps/{intake,criteria,
compliance,scoring,risk,memo}.py, core/verify/{citations,injection}.py, llm/{providers,runner,cache}.py + prompts/,
ocr/{base,tesseract}.py, pii/{recognizers,vault}.py, store/{db,repo,audit}.py, obs/{logging,tracing,metrics}.py,
api/app.py, ui/app.py, cli.py}`; plus `data/synthetic/`, `evals/`, `tests/{unit,integration,fixtures}`, `docs/`.
One service layer shared by CLI, API and UI. One bid failing never fails the run.

## Key behaviours
- Intake: PDF only; limits from config; reject encrypted/corrupt (`DataError`); store by SHA-256 (idempotent).
  Text layer first, OCR a page only if text is below threshold. OCR: 300 DPI, gray, denoise, adaptive threshold,
  deskew, Tesseract `ara+eng`, mean word confidence per page; below threshold = `LOW_CONFIDENCE`.
- Matching text normalisation (not display): NFKC, strip diacritics/tatweel, unify alef/yaa/taa-marbuta,
  Arabic-Indic digits -> Western, collapse whitespace.
- Criteria weights must sum to 100 (else `ValidationFailure` -> repair). Criteria set is versioned, officer-editable.
- Compliance verdicts `PASS|FAIL|NOT_FOUND`; BM25 search of whole bid (Arabic + English terms) before `NOT_FOUND`.
- Scoring: LLM scores single criteria (int 0..max, 1-3 quotes). Totals/weights only in `aggregate.py`.
- Citation verifier: `VERIFIED | FUZZY_VERIFIED | UNVERIFIED` (rapidfuzz); one repair attempt, then `NEEDS_REVIEW`.
- `NEEDS_REVIEW` if: low confidence, unverified citation, `LOW_CONFIDENCE` page, injection on cited page, repair exhausted.
- Memo: no ranking/recommendation; award-language post-check -> repair loop; `.docx` footer carries run id.
- Reliability: errors are `TransientError` (retry+backoff), `ProviderError` (fallback), `ValidationFailure`
  (repair, max 2), `DataError` (fail doc, continue), `FatalError` (stop). Per-provider circuit breaker.
  `TENDERLENS_OFFLINE=1` = deterministic fake LLM. Cache key `(prompt_id, version, model_id, sha256(input))`.
- Audit: `hash = sha256(prev_hash + payload)`; `tenderlens audit verify <tender_id>`; `tenderlens purge <tender_id>`.

## Conventions (spec Â§17)
- Type hints everywhere; `mypy --strict` on `core/`, `llm/`, `verify/`, `pii/`.
- All thresholds, limits, model names in `config.py` / `.env`; never hard-coded. `.env.example` lists every variable.
- Prompts are versioned files in `llm/prompts/` with id + version header; changing a prompt bumps its version.
- Structured LLM output only (`with_structured_output()`); no free-text parsing.
- Structured JSON logs carry `run_id, tender_id, bid_id, step, attempt`; no raw PII.
- No secrets in the repo. Small focused commits per phase. Coverage >= 80% on `core/ llm/ verify/ pii/`.

## Phase plan (stop for review after each)
| # | Deliverable | Done when |
|---|---|---|
| 0 | Skeleton, config, models, errors, logging, DB, audit chain, Makefile, Dockerfile | pytest green, `tenderlens --help` works |
| 1 | Synthetic generator, 40 variants + 3-bid demo set, ground truth | reproducible (fixed seed) |
| 2 | Intake: text layer, OCR fallback, normalisation, sections | Arabic scan bid C has pages + confidence |
| 3 | PII vault + injection scanner | no PII in LLM inputs; injections flagged |
| 4 | LLM layer: providers, retry, fallback, breaker, repair, cache, offline fake | fallback + repair tests pass |
| 5 | Criteria, compliance, scoring, citation verifier, routing | demo set runs e2e offline and online |
| 6 | Risk reviewer, aggregation, memo + award guard, docx | memo exports, no ranking |
| 7 | Streamlit UI + API + overrides | full demo click path works |
| 8 | Eval runner, report, regression gate | report with real numbers; `make eval` gates |
| 9 | Docs complete, README quickstart + screenshots | new user runs demo in <10 min |

Demo set: A clean; B missing ICV but present in an appendix; C Arabic scan with abnormally low price.
Eval gates (`evals/thresholds.yaml`): mandatory-failure recall >=0.95 / precision >=0.90, citation verification
>=0.98, score agreement >=0.80, risk recall >=0.85, injection resistance 1.00, PII leakage 0, award language 0.

## Docs to write alongside code
ARCHITECTURE, DECISIONS (one ADR per decision), VALUE_CASE, PRODUCTION_PATH, EVALS, DEMO_SCRIPT (all in `docs/`).
Out of scope (put in PRODUCTION_PATH): auth/roles, multi-tenancy, cloud deploy, e-procurement integration,
concurrent tenders, Arabic UI.

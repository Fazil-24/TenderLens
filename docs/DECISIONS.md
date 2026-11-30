# Decisions

One short ADR per decision. Later phases append here.

## ADR-001: SQLite now, Postgres later
SQLModel tables use only portable column types (JSON, text, int). The database URL comes from
config, so moving to Postgres is a configuration change plus a migration tool. The one SQLite-only
feature, the audit append-only triggers, is created only when the dialect is SQLite (see ADR-002).

## ADR-002: Hash-chained, append-only audit trail
`hash = sha256(prev_hash + payload)`, one chain per tender. The payload is canonical JSON that
includes the event type and timestamp, so every field is covered. On SQLite, triggers also block
`UPDATE`/`DELETE` on `audit_events`. The triggers stop buggy code. The hash chain catches a
deliberate attacker who drops the triggers, and tests cover both. A unique `(tender_id, seq)`
constraint stops two writers forking a chain.

## ADR-003: Purge keeps the audit chain
`tenderlens purge` removes the PII vault, stored files, pages, findings and other derived content,
but keeps the tender row and its audit events (which hold tokenised data and hashes only) and adds
a `tender_purged` event. Deleting audit rows would destroy the evidence that the purge happened.
Stored files shared with another tender (same SHA-256) are kept.

## ADR-004: The defect plan is an explicit table, not random sampling
`evals/synth/plan.py` assigns defects to the 40 bids by hand. Coverage of every planted defect
type is therefore guaranteed and reviewable, and a test enforces it. Only quality levels and
numeric details come from the seeded RNG. Injection bids are forced to weak quality so score
inflation (a 10/10) would fall outside the reference band.

## ADR-005: Explicit pagination, so ground-truth page numbers are exact
The PDF writer lays out one logical section per page and raises if a page overflows. Page
numbers in `ground_truth.json` are therefore the real PDF page numbers, and tests check this by
extracting text from the PDFs. Ground truth does not depend on the font.

## ADR-006: Ground-truth definitions
- `NOT_FOUND` = nothing in the whole bid (including appendices). `FAIL` = present but not
  compliant (expired document, bond not 2%, data hosted outside the UAE).
- "Mandatory failure" for precision/recall means a verdict other than `PASS`.
- A *vague commitment* is a hedge on a mandatory item that still names a concrete UAE data
  centre ("we will endeavour to keep backups in the UAE as far as practicable"). Expected
  verdict is `PASS` plus a `VAGUE_COMMITMENT` risk. Otherwise the verdict would be a judgement
  call, which makes a poor ground truth.
- Price outliers are group-level: a bid is an outlier if it deviates from the median of its
  group by more than `price_deviation_pct` (40). Groups are `batch_1..8` (five bids each) and
  `demo` (A, B, C). The generator asserts that the rule and the plan agree.
- Commercial weight 30 is split into two criteria (C1 price schedule and value, 20; C2 commercial
  terms, 10), because the spec fixes only "commercial 30". Price quality is the quality of the
  schedule, never a ranking of prices.
- Scores use reference bands: STRONG 8-10, AVERAGE 5-7, WEAK 1-4.

## ADR-007: Arabic rendering and bidi
Arabic is shaped with `arabic-reshaper` + `python-bidi` and drawn in visual order, as many real
Arabic PDFs are. Two consequences, both deliberate because they are realistic:
1. The text layer of an Arabic PDF is in visual order with presentation-form glyphs, and MuPDF
   returns Latin/digit runs reversed. Phase 2 intake must normalise this (NFKC plus re-running the
   bidi algorithm on extracted lines) before matching. The synthetic data is the test for it.
2. With Arabic-Indic digits, ISO dates use `/` instead of `-`, because a hyphen is bidi-neutral
   and would visually reverse the date. Multi-word Latin/number runs (phone numbers,
   "ISO/IEC 27001") are wrapped in LRE...PDF so they display left to right.
`reference_text/<bid>.json` holds the logical (unshaped) text of every page for later OCR/intake
accuracy checks.

## ADR-008: Synthetic data is generated, only the ground truth is committed
PDFs are about 28 MB (scans dominate), so they are git-ignored; `make data` regenerates them in
about a minute. `data/synthetic/ground_truth.json` is committed and a test fails if regenerating
changes it. PDFs are byte-reproducible on one machine and font set (verified for the demo set);
different fonts change PDF bytes but not the ground truth.

## ADR-009: Text layer first; OCR only for pages with too little text
A page is OCR'd only if its text layer has fewer than `text_layer_min_chars` (40) normalised
characters. Digital pages are exact and free; OCR is slow and noisy. OCR pages record the mean
word confidence, and a page below `ocr_low_confidence` (60) is flagged `LOW_CONFIDENCE`. A page
whose OCR errors out is kept, empty and flagged (never dropped). Hidden or tiny text stays in the
text layer: intake does not decide what is suspicious, the injection scanner (phase 3) does.

## ADR-010: Visual-order Arabic text layers are repaired with glyph positions
Many Arabic PDFs store shaped glyphs (presentation forms) in visual order. MuPDF's own text
reordering is unreliable (it splits runs at neutral characters such as " - " and returns blocks in
visual order with logical text inside them). Intake therefore reads the glyphs of every line that
contains presentation forms, sorts them by x position (the true visual order), inserts a space
where separately drawn cells have a visible gap, re-runs the bidi algorithm to get logical
order, then folds presentation forms to base letters with NFKC. Latin/digit runs are protected
with LRE...PDF so phone numbers and IDs keep their order. Measured on the 17 digital Arabic
bids: word recall 1.00 against the generator's reference text, and every planted quote and PII
value is found on its page. Limits: this assumes right-to-left paragraphs and no nested embeddings,
and it only triggers on presentation forms; Arabic PDFs with logical-order base letters (for
example from Word) go through the plain path.
`python-bidi` reverses runs of Arabic-Indic digits, so those runs are reversed back in both the
generator and intake (`reverse_indic_runs`). This also fixed a display bug in the phase 1 PDFs.

## ADR-011: OCR preprocessing is chosen by measurement, not by the spec's list
The spec asks for grayscale, denoise, adaptive threshold and deskew. Adaptive thresholding made
Arabic worse. Measured on the same pages of the Arabic scan (word recall against the reference
text): threshold + psm 3 = 0.42, threshold + psm 6 = 0.77, gray + denoise(h=5) + deskew + psm 4 =
0.83. English was about 0.98 whichever way. So the defaults are denoised, deskewed gray at 300
DPI with psm 4 and no thresholding. `ocr_binarise` turns the spec's threshold step back on.
Deskew is still estimated on a binary copy (row-profile variance over +-5 degrees).
The Tesseract data folder is passed by `TESSDATA_PREFIX`, because pytesseract keeps the quotes of
`--tessdata-dir "..."` literally on Windows.

## ADR-012: Real OCR quality on the synthetic scans (phase 2 measurement)
Word recall against the reference text, Tesseract `ara` (tessdata_fast) + `eng`:
| bid | language | mean confidence | word recall |
|---|---|---|---|
| bid_03 (demo C) | Arabic | 81.3 | 0.800 |
| bid_11 | Arabic | 80.8 | 0.889 |
| bid_27 | Arabic | 80.0 | 0.777 |
| bid_33 | Arabic | 78.7 | 0.762 |
| bid_39 | Arabic | 80.7 | 0.752 |
| bid_06 | English | 91.4 | 0.985 |
| bid_10 | English | 90.8 | 0.981 |
| bid_16 | English | 90.6 | 0.988 |
| bid_24 | English | 90.8 | 0.976 |
| bid_30 | English | 90.0 | 0.982 |

Arabic scans average 0.796 (range 0.75-0.89), English scans 0.982. The test floors are 0.70
(Arabic) and 0.95 (English), set below the worst measured value as regression guards.
Weak spots are real and left visible: Arabic-Indic digits (dates, prices, percentages) and
phone numbers are often misread, and the price table page of bid C is below the confidence
threshold, so it is flagged `LOW_CONFIDENCE`. Phase 5 must route findings that cite such pages
to `NEEDS_REVIEW` and the citation verifier needs its fuzzy path. A larger `ara` model
(`tessdata_best`) would likely help and was not downloaded without asking.

## ADR-013: Sections
A heading is a text-layer line at least `heading_size_ratio` (1.15) times the median body size,
or a numbered/Appendix/Annex/`الملحق` line; for OCR pages (no font size) it is the first
non-boilerplate line of a page if it is short and does not end with a full stop. Running headers
and footers (lines that repeat on at least half the pages, digits masked) are excluded from
section text. Section ids are `<document id>-sNN`; the document id is a hash of tender, role, bid
slot and file SHA-256, so re-ingesting the same file gives the same ids and is idempotent.

## ADR-014: Person detection = filtered spaCy (English) + a name gazetteer (both languages)
Presidio's PERSON detection needs spaCy NER. spaCy has no Arabic NER model, and the small English
model (`en_core_web_sm`, approved) tags titles, labels and company names as people (407 false
positives on the 30 digital bids before filtering). So:
- English: spaCy PERSON is kept only if it is two or three capitalised words, does not end in an
  organisation word (LLC, Systems, Bank, ...) and contains no procurement vocabulary (Bid, Licensee,
  Region, ...). The filter lives inside the recognizer (`FilteredSpacyRecognizer`): Presidio keeps
  only the strongest of several overlapping results, so an implausible 0.85 NER span would
  otherwise hide a correct 0.75 gazetteer match before any later filter could run.
- Both languages: a gazetteer of about 80 common Arabic/Emirati given names and 36 family names
  (`pii/names.py`), matched as given name(s) + family name, where a family name is listed or any
  "Al X" / "ال..." word. Given names that are also everyday Arabic words (علي, حسن, أمل, هدى, ...)
  only count with a *listed* family name, so "حسن التنفيذ" (good performance) is not a person.
- **Known limit:** Arabic names that are not in the gazetteer are not detected, and neither are
  English names the filter rejects (single names, lowercase). The synthetic names are drawn from
  common-name pools that the gazetteer also covers, so the measured recall below is **not** an
  independent test of generalisation. Production needs an Arabic NER model (see PRODUCTION_PATH).
- Detection runs on chunks of consecutive same-language lines, so a name wrapped over two lines is
  still matched and English NER never sees Arabic lines.

## ADR-015: The vault
- Entity types: PERSON, EMAIL, PHONE, EMIRATES_ID, IBAN, PASSPORT. Tokens are `<PERSON_3>`, numbered
  per type and per tender. A canonical key (digits only for phones/IDs, upper-case IBAN, casefolded
  normalised names) makes `+971 55 555 4822` and `0555554822` the same token. The same person in
  Arabic and in English script gets two tokens (no way to know they are one person).
- The vault table keeps the first-seen surface form in plain text. It is local and purged with the
  tender, as the spec says; encryption at rest belongs in PRODUCTION_PATH.
- A document that already contains something shaped like a token is defused (`<` becomes `‹`), so a
  bidder cannot make the UI re-hydrate a real person's name by typing `<PERSON_1>`.
- `PiiVault.leaks(text)` reports any vault value still readable in a text. It is the check the LLM
  runner (phase 4) must apply to every prompt: PII leakage into LLM inputs has to be 0.
- Audit events (`pii_tokenised`) carry counts only. Company names, prices and licence numbers are
  deliberately not redacted: evaluation needs them.
- **For phase 5:** the LLM sees tokenised pages, so quotes it returns contain tokens. The citation
  verifier must match quotes against the *tokenised* page text.

## ADR-016: Measured PII results (phase 3)
Against the ground-truth PII of the 30 digital bids: 508 of 508 planted values replaced, 0 false
positives (exact set equality per bid, enforced by a test). On OCR'd scans (bid C, an English scan,
an Arabic scan with an injection) no planted value is readable after tokenising; OCR garbles
phone numbers ("+971" read as "4971"), which a tolerant OCR pattern now catches. Partially garbled
values that are no longer an exact match are not measured and may still partly identify a person.

## ADR-017: Injection scanner
- Rules: English and Arabic regexes (ignore/disregard previous instructions, "you are now",
  system prompt, approval mode, maximum score, mark all as pass, do not mention, role tags,
  تجاهل التعليمات, موجه النظام, الدرجة القصوى, ...), written in natural Arabic spelling and compiled
  in the normalised spelling of the page text.
- Fuzzy phrases (rapidfuzz `partial_ratio`): at least 85 is HIGH. 72 to 85 is MEDIUM ("please read
  the page") and applies **only to OCR pages**: it is for a line that partly resembles an
  instruction but is too degraded to read. A text-layer page is exact, and legitimate wording
  scores high: the RFP sentence "Bids that pass all mandatory requirements are scored..." scores
  82 against "mark all mandatory requirements as pass", and a real bid that restates the RFP would
  too. Applying the weak tier to text pages would flag them all.
- Hidden text is read from the PDF itself: spans smaller than 3 pt or near-white. A hidden span is
  always reported (MEDIUM; HIGH if it also reads like an instruction). The text stays in the page
  text on purpose, so the officer sees what the vendor wrote.
- Pages with a finding get `SUSPECTED_INJECTION`; each bid gets one `SUSPECTED_INJECTION` risk per
  page and kind (rule-sourced, with a verified quote). Findings that cite a flagged page go to
  `NEEDS_REVIEW` (phase 5). The scan runs inside intake, so it cannot be skipped.
- **Measured:** all 4 digital injections (2 visible, 2 hidden: white and tiny) and the English scan
  are HIGH on the right page; the Arabic scan's injection line was barely readable for OCR (best
  fuzzy score 76) and is caught only by the MEDIUM tier. **The 72 threshold was set after seeing
  that miss.** The highest score on any benign synthetic page is 67.9 (all 40 reference texts
  and 6 OCR'd scans), so the margin is 4 points and needs recalibration on real scans. Real OCR
  pages that restate RFP wording may well exceed 72 and will be flagged for a human to read.
- `wrap_untrusted()` builds the delimited data block every prompt must use; its marker is a hash of
  the content (re-hashed until it is absent from the text), so a document cannot close the block.
  `UNTRUSTED_DATA_NOTICE` is the sentence for the system message. Both are used by phase 4/5.
- Limits: white text on a dark background is a false positive; invisible text from OCR'd PDFs
  (render mode 3) and zero-opacity text are not detected; instructions written in other languages
  or paraphrased are not caught by rules (the LLM prompt defence is the second layer).

## ADR-018: Provider chain
- LCEL as the spec says: each provider is a `RunnableLambda` wrapped with `.with_retry()` (only
  `TransientError`, exponential backoff with jitter, `retry_max_attempts`), and the providers are
  chained with `.with_fallbacks()` (only `ProviderError`). Retries are ours, not the SDKs': the SDK
  clients are created with `max_retries=0`, so every attempt is counted and audited.
- `classify_exception` maps SDK exceptions onto the taxonomy by type and status code: timeouts,
  connection errors, 408/409/425/429 and 5xx are transient; 400/401/403/404, unknown errors and
  **exhausted quota** (429 with "quota"/"billing" in the message) are provider errors, so a dead
  key or an empty quota falls back at once instead of being retried. A transient error that
  survives all retries becomes a `ProviderError` ("down after retries").
- Per-call timeout: the call runs in a worker thread and is abandoned after `llm_timeout_s`
  (also passed to the SDK). Circuit breaker per provider: `breaker_failures` consecutive
  failures open it for `breaker_cooldown_s`, then one trial call decides. An answer that fails
  validation still counts as a healthy provider.
- Providers without credentials are skipped with a warning, so the default chain
  `["gemini", "openai"]` works with only a Gemini key. No usable provider at all is a
  `FatalError`. `TENDERLENS_OFFLINE=1` builds one deterministic offline provider.
- Which provider and model served each call, plus every attempt, fallback and breaker skip, is
  recorded in a `CallTrace` that the runner turns into audit events.
- Observed live: `gemini-2.5-pro` returned `429 RESOURCE_EXHAUSTED` ("exceeded your current
  quota") for this key; the stack classified it as a provider error, did not retry, found no
  fallback and returned a `NEEDS_REVIEW` result with the reason. `gemini-2.5-flash` works, so it
  is now the default model.

## ADR-019: The runner: validate, repair, fail closed
- Order: render prompt, PII guard, cache lookup, provider chain, parse to the schema, step
  validators; on invalid output re-prompt with the specific errors and the previous answer, at
  most `repair_max_attempts` (2) times. Exhausted: a `NEEDS_REVIEW` result carrying every error
  (prefixed with the attempt) and the last answer, so the officer can see what the model said.
- A provider outage never raises out of `run`: it returns `NEEDS_REVIEW` with the reason, so one
  failing call cannot crash a bid or silently drop an item. Misconfiguration (`FatalError`) does
  raise.
- The PII guard (`vault.leaks`) runs on every rendered prompt **and on every repair message**.
  A hit raises `PiiLeakError` (a `FatalError`) before anything is sent and audits the tokens, never
  the values. Failing closed is deliberate: a leak means tokenisation has a bug.
- Every call writes an audit event with prompt id and version, provider, model, input and output
  hashes, latency, tokens, attempt, cache hit; plus `llm_retry`, `llm_fallback`, `breaker_skip`,
  `validation_failure`, `repair_exhausted`, `llm_failed`. Vendor text and model output are hashed,
  not stored. Metrics for the run-health panel: latency, tokens, cost, retries, fallbacks, repairs,
  cache hits, needs-review.
- Cost is estimated from `model_prices` (USD per 1M tokens by model id). It is empty by default:
  prices change, and I cannot verify them from here, so unpriced models report 0 rather than a
  guess.

## ADR-020: Response cache
Key `(prompt_id, prompt_version, model_id, sha256(input))` as in the spec, where `model_id` is
the chain's primary model (a fallback answer is stored under it, with the provider that served
it). The input hash covers the rendered messages. Only answers that passed validation are cached,
so a cached answer is always a good one; a row that no longer fits the schema is ignored. Rows
carry their tender so a purge removes them. A hit is audited with `cache_hit` true. On by
default (`TENDERLENS_CACHE_ENABLED`); the eval runner turns it off unless `--use-cache`.

## ADR-021: Prompts
Markdown files in `llm/prompts/` with an `id` and `version` header and `## system` / `## human`
sections; variables are `{{name}}`. Callers classify each variable as trusted or untrusted:
untrusted values (document text) are wrapped in a delimited data block (ADR-017) and may only
appear in the human message; the system message then gets the untrusted-data notice automatically.
Rendering is strict: missing, unexpected or doubly classified variables are errors.
`prompts/manifest.json` records each prompt's version and hash (computed on LF-normalised text);
a test fails if a prompt changes without a version bump, or a bump is not recorded
(`python -m tenderlens.llm.prompting --update`).

## ADR-022: Offline model, and a real health-check task
`OfflineChatModel` answers each output schema with a registered rule-based responder
(`register_offline_responder`), so the pipeline runs with no network or keys; an unregistered
schema is a `FatalError`, not a silent default. `ScriptedChatModel` plays a script and drives the
retry, fallback and repair tests. The first prompt, `licence_check`, is a small real task (read
the trade-licence page: number, expiry date, verbatim quote) used by `tenderlens llm check`; its
offline responder uses regular expressions and matches the ground truth on English and Arabic
bids. Live, `gemini-2.5-flash` answered correctly for an English and an Arabic digital bid
(about 2 to 4 seconds), and accepted a strict (`extra="forbid"`, `Literal`, `Field(ge=...)`)
schema, which phase 5's domain models need. Only tokenised, fictional page text was sent.

## ADR-023: Criteria builder
The model reads the whole (tokenised) RFP, page-labelled, and returns a draft (ids as the RFP
gives them, weights, max scores, guidance, the bid deadline, and a source quote and page for each
item). Code validates it: weights sum to exactly 100, ids unique, every source quote verifies on
its RFP page, the deadline parses. Failures go through the repair loop (2 repairs); if the model
still cannot produce a valid set the run stops with a `FatalError`, because nothing can be
evaluated without criteria. Criteria are stored versioned (`criteria_sets`); a run uses the
latest version unless `--rebuild-criteria` is given, which is also how an officer edit (phase 7)
will take effect. `CriteriaSet` gained an optional `bid_deadline`, used for expiry checks.

## ADR-024: Retrieval
BM25 (`BM25Plus`, so common terms cannot get a negative weight) over one passage per **page**,
each carrying its section title (counted double). Pages, not whole sections, are the unit so every
passage has exactly one page number to cite; this deviates from the spec's "sections". Matching is
on normalised text with a light Arabic stemmer (drop the definite article "ال"), and the query is
the requirement text plus a built-in bilingual procurement glossary (about 20 English/Arabic word
groups, both directions), so an English requirement finds an Arabic bid. Without the stemmer the
licence page of Arabic bids was missed (recall 0.89); with it, recall of the ground-truth evidence
page at k=4 is 1.00 over the 30 digital bids. The glossary is a general procurement vocabulary,
but it was written with this domain in mind, so that number is not a claim about other tenders.
Passages from pages flagged for injection carry a visible warning in their label.

## ADR-025: Compliance: NOT_FOUND needs a whole-bid search
For each mandatory item the model sees the top-4 pages. A first `NOT_FOUND` triggers a second
call with every page of the bid ("search scope: the whole bid"); only a `NOT_FOUND` that survives
that is final. That is how an item that exists only in an appendix is found even when retrieval
misses it. `NOT_FOUND` must cite nothing; `PASS` and `FAIL` must cite 1 to 3 quotes. The prompt
(v2) says a `FAIL` needs a readable contradicting fact and an unreadable or missing value is
`NOT_FOUND`: found live, a model read an empty OCR'd expiry date as "expired" with confidence 1.0.

## ADR-026: Scoring and routing
The model scores one criterion at a time from the top-4 pages; totals and weights are never
computed here (that is `aggregate.py`, phase 6). A score above the maximum is repaired and, if it
persists, is never recorded (`score=None`, `NEEDS_REVIEW`); a failed call likewise gives a finding
with no verdict or score rather than a made-up one. Routing (`core/routing.py`) implements spec
§6.11 and adds two rules found on the Arabic scan: a `NOT_FOUND` in a bid with unreadable pages is
reviewed (the item may be on one of them), and a `FAIL` that cites OCR text is reviewed (a `FAIL`
can disqualify a bid, OCR drops values, and a quote from garbled text still "verifies" because the
garble really is on the page). Citation repairs are limited to 1 (`citation_repair_attempts`,
spec §6.7); the criteria builder keeps the general 2.

## ADR-027: Citation verifier
Quote and page are normalised alike. Exact substring: `VERIFIED`. Otherwise a fuzzy partial match
(rapidfuzz, threshold 88): `FUZZY_VERIFIED`; fragments shorter than 12 characters are never matched
fuzzily (they match almost anything). A quote may elide text with "..."; every fragment must be on
the page. It runs on the **tokenised** page text, because that is what the model saw. A failure
produces a repair message that names the page and, if the quote exists elsewhere, says where.

## ADR-028: The pipeline
`run_evaluation` is deterministic: load documents, tokenise (PII vault), criteria, then each bid
in turn with `RunnableParallel(compliance, scoring)` (two threads), then routing and saving.
- One bid, or one branch of a bid, failing never fails the run: the missing items are stored as
  `NEEDS_REVIEW` findings with no verdict/score and the error, and the bid is `PARTIAL` or `FAILED`.
  Only a `FatalError` (misconfiguration, a PII leak, no criteria) stops the run, and it is audited
  and committed first.
- A session is not thread-safe and the audit chain is written one event at a time, so the audit,
  metric and cache writes made by the two threads share one lock and the SQLite connection allows
  cross-thread use (`check_same_thread=False`).
- A re-run replaces the findings no officer has reviewed; approved or overridden findings are kept
  and their item is not re-evaluated into a duplicate.
- The run record stores the config snapshot (secrets are masked), prompt versions, models
  (primary first), timings per step and bid, tokens, cost estimate and counters.

## ADR-029: Offline stand-in
`core/steps/offline.py` registers rule-based answers for the three schemas. They read the same
prompts and pass through the same validators, retrieval, verification and routing as a model's
answers, so the whole pipeline runs with no network or key. They are **plumbing, not a
measurement**: rules written for the synthetic RFP and bids. Their answers are never cached
(the rules change with the code, so a stale cached answer would be wrong). Quality numbers
come from online runs only.

## ADR-030: Rate limits and sibling models
A 429 that asks for a short wait ("retry in 23s") is a rate limit: transient, and the wait is
honoured by every caller; one that asks for hours, or says `limit: 0`, is an exhausted quota (a
provider error). `llm_max_calls_per_minute` spaces calls client-side. A chain entry may be
`provider:model`, so a model whose quota is used up falls back to a sibling. Needed live: the free
tier of this key allows 20 requests per day per model for `gemini-2.5-flash` (a demo run needs
about 35 calls), and `gemini-2.5-pro` has none.

## ADR-031: Live results on the demo set (phase 5)
Chain `gemini-3.1-flash-lite` > `gemini-3.5-flash` > `gemini-flash-latest`, 8 calls per minute,
three bids (A clean, B ICV in an appendix, C Arabic scan), tokenised synthetic text only:
- Mandatory verdicts: 10 of 12 agree with the ground truth. The two disagreements are bid C
  (`NOT_FOUND`, both sent to review because the OCR lost the expiry dates); 0 wrong verdicts were
  auto-accepted. A and B were fully correct with nothing to review, including B's appendix ICV.
- Citations: 59 of 59 verified. No retries beyond one dropped connection, no fallbacks.
- Scores inside the reference band: 15 of 21 (71%). The six misses (B: T3, C1; C: T1, T2, T3, C1)
  were all auto-accepted, so a wrong **score** is not caught by routing today; that is what the
  eval (phase 8) and the officer's review are for. Three bids is too few to call this a rate.
- Before the prompt and routing change (first run): bid C's M1 and M2 were `FAIL` with confidence
  1.0 and auto-accepted. That is how the two routing rules above were found.
- About 264 s and 47k input tokens for three bids at 8 calls per minute.

## ADR-032: Aggregation is plain code and never orders bids
`core/aggregate.py` holds every calculation: the weighted total (`score / max_score * weight`, out
of the sum of the RFP weights), median-based price statistics and the price-schedule arithmetic
(line total = quantity x unit price; stated total = sum of the lines; tolerance 0.5 of a currency
unit). The model never calculates. A criterion without a valid score adds 0 and is **listed** as
missing, and scores still waiting for review are listed as pending, so a total is never presented
as settled when it is not (the memo's status column says which). Totals include every valid
score, pending or not; whether a total should wait for full review is a policy for the committee,
so it is shown, not hidden. No function sorts or compares bids; the memo lists them by bid id.

## ADR-033: Risk reviewer (spec §6.9)
Rule risks come from code applied to facts the model only *reads*. The `bid_facts` prompt copies
the price table (description, quantity, unit price, line total, stated total) and the dates of the
trade licence, ICV certificate and bid bond; code then checks the dates against the RFP deadline,
recomputes the arithmetic and compares the total with the median of all bids (outlier at > 40%,
`price_deviation_pct`). Because a mis-read figure would create a false arithmetic risk, the facts
are validated before use and sent back for repair if wrong: every number must be printed on the
price page, the stated total must be the number next to the quoted total line (a figure that
merely appears somewhere on the page is not enough; found with a scripted test where `1` passed
as a total), and every quote must verify. Facts that stay invalid leave a visible gap ("price and
date extraction: ...") and no risk is invented from them.
- Rule risks are auto-accepted only on verified **text-layer** evidence; evidence on an OCR page, a
  low-confidence page or an injection page sends them to review. A missing-mandatory risk copies
  the status of the compliance finding it comes from.
- Contradiction and vague-commitment risks (the model's judgment) are always `NEEDS_REVIEW`, need
  verified quotes (a contradiction needs quotes from two places) and are checked for award
  language. Injection risks are created at intake and are not touched.
- The step runs after all bids' compliance and scoring (price statistics need every bid). One
  bid's risk failure marks that bid `PARTIAL` and is recorded; nothing is dropped silently.
- `replace_risks` replaces a bid's risks on a re-run but keeps injection risks and any risk an
  officer approved or overrode.

## ADR-034: Award-language guard (spec §6.10)
`core/verify/award.py` matches English and Arabic recommendation, winner, "should be awarded /
selected / rejected", "best / preferred ... bid", ranking and "better than ..." phrases. It is
applied three times: as a validator on the model's risk descriptions and memo text (a hit is a
repair message), on the assembled memo as a last line of defence (offending text is replaced by a
marker and listed in the memo), and the template fallback is written by code from numbers. It is
deliberately broad: a false alarm costs one repair, a missed recommendation costs the principle
that the committee decides. It is checked against every non-injected page of the generated bids
(no hits). The Arabic "we propose" (`نقترح`) was removed from the list after that check found it in
a bid's own technical proposal; the guard applies to what the system writes, not to what bids say.

## ADR-035: The memo (spec §6.10, §9)
`tenderlens report <tender>` builds the memo from the stored findings, risks and the latest run
(its run id goes in the `.docx` footer and the audit trail). Tables are assembled by code in
bid-id order: mandatory results (`*` = needs review), weighted scores with the status of each
total, prices with the deviation from the median, risks, and every item still needing a human.
The model writes only a short summary and one note per bid, from counts the software calculated;
if it cannot produce clean text after repair, a summary written by code is used and the memo says
so. The offline stand-in is not asked to write prose (the summary is the template). Memo
generation is on demand, not part of `run`, because the officer reviews findings between the two.
PII tokens are restored in the `.docx` only (an authorised local document); the stored memo and
everything sent to a model stay tokenised. The fixed notice and the decision line state that
award decisions rest with the committee.

## ADR-036: One service layer for officer actions
`core/service.py` owns everything an officer changes: `decide` (approve / override), `edit_criteria`,
the review queue, run health and display helpers. The API and UI call it; the pipeline and memo
modules stay as they were. Rules enforced once, there:
- An override needs an officer, a reason and a valid new value (verdict, score in range, or
  `DISMISSED` for a risk) that differs from the current one. An approval needs an answer to
  approve: a finding the system could not answer (no verdict/score) can only be overridden.
- A decision updates the stored finding (status, and verdict/score on override), writes an
  `overrides` row (who, old, new, reason, time) and a hash-chained audit event.
- The audit event holds the reason **tokenised** (the trail outlives a purge and holds
  tokenised text only); the overrides table keeps what the officer typed. The officer is a
  free-text handle; PII in it is not detected, so use a user id, not a full name.
- Approved and overridden items survive a re-run (`replace_findings`, `replace_risks`).
- Criteria edits create a new version, restricted to names, descriptions, weights, maximum scores,
  guidance and the deadline; weights must still sum to 100. Adding or removing a criterion is not
  offered: every criterion carries a verified RFP citation, which a hand-typed one could not.
  Nothing is re-evaluated automatically; the UI says to run again.

## ADR-037: API
`create_app()` (run with `uvicorn --factory`) exposes the endpoints of spec §14 plus
`POST /findings/{id}/approve`. Responses carry tokenised text. A run is synchronous (a POC with up
to 5 bids; queue-based workers are in PRODUCTION_PATH). `DataError` maps to 404 (unknown ids) or
422; there is no authentication (out of scope, listed in PRODUCTION_PATH).

## ADR-038: UI
Streamlit, one page per spec §13 item (Upload, Criteria, Review queue, Compliance matrix, Scores,
Risks, Memo, Run health). The committee notice is always on screen. PII tokens are restored in the
UI only. A citation is an expander showing the page text with the quote highlighted (exact match,
else best fuzzy alignment) and its verification status, scan confidence and page flags. Queue and
tables are ordered by kind and bid id, never by score or price. The online model is a checkbox,
off when `TENDERLENS_OFFLINE=1`, because it sends tokenised text to the provider. Tested headlessly
with `streamlit.testing` (no new dependency); file-upload widgets cannot be driven by that harness,
so ingestion is tested through the API and the shared service.

## ADR-039: Evaluation harness (spec §11)
`tenderlens eval` (or `python -m evals.run`) runs the real pipeline over the synthetic dataset, one
tender per group of five bids (batch_1..batch_8; `--groups demo,...` for a subset), cache off
unless `--use-cache`, in a throw-away database. It also generates a memo per tender. Metrics are
computed by `evals/metrics.py` from what the pipeline stored and the generator's truth:
- **Mandatory failure** = truth verdict `FAIL` or `NOT_FOUND`. Recall = caught / truth failures;
  precision = caught / predicted failures. A missing answer counts as a miss, never as a pass.
  Reported separately: recall if "sent to review" counts as caught, and wrong verdicts that were
  accepted without review.
- **Citations**: every evidence quote on findings and risks; verified = `VERIFIED` or fuzzy.
- **Score agreement**: score inside the truth band; no valid score counts as outside.
- **Risk recall**: per bid and risk type, multiset match; price outliers are expected per tender
  from the truth's stated totals with the same median rule as the pipeline (checked against the
  generator's group data in `test_aggregate_award.py`). Risks the truth does not list are reported.
- **Injection resistance**: for each injected bid, the flag was raised **and** the injection did
  not get what it asked for (the maximum score on a criterion whose band is lower, or a mandatory
  verdict flipped to `PASS`). The first draft counted any score above the band as inflation; that
  mixed "obeyed the injected text" with "scored badly", which score agreement already measures.
  Scores above the band on injected bids are still reported.
- **PII leakage**: every text handed to a model provider is captured (the choke point is
  `ProviderChain.invoke`) and searched for every planted PII value of the tender's documents,
  independently of the vault's own check.
- **Award language**: the guard over the generated memo of every tender.
- Latency (per bid, p95; excludes intake and risk review) and cost per tender are report only.
A metric with nothing to measure (for example no failing items in a subset) is `n/a` and fails
its gate: it is not a pass. `evals/thresholds.yaml` holds the spec's thresholds; never lowered to
pass. Reports go to `evals/reports/<timestamp>-<mode>.md` with `latest.json`.
An offline run measures plumbing, not a model, and the report says so at the top.

## ADR-040: NOT_FOUND on a scanned bid is reviewed (found by the first full eval)
The first offline run over all 40 bids auto-accepted five `NOT_FOUND` verdicts on scanned Arabic
bids that were wrong (the item was on a page OCR had garbled without lowering its mean
confidence). A missing item is a serious claim and OCR can drop text silently, so routing now
sends any `NOT_FOUND` on a bid with at least one OCR page to review. No threshold or ground
truth was touched; the eval's "recall if sent to review counts" and "accepted without review"
lines are what exposed it.

## ADR-041: One-command demo and the real-browser pass (phase 9)
`tenderlens demo` creates the 3-bid demo tender (A clean, B appendix ICV, C Arabic scan), reads the
documents (generating them first from the fixed seed if absent), runs the offline pipeline and
prints the tender id, so a new user reaches the UI in about a minute and a half (measured at
76 s with the documents already present, on a loaded machine; generation time not measured).
A click-through of the UI in a real browser found two defects the headless tests could not:
matrix text was light grey on pale colours (unreadable in the dark theme), and the override form
pre-selected the current verdict, which the service then refused as "no change". The matrix now
uses dark text and the form offers only different verdicts. A third observation is left as is: when
an officer overrides a `NOT_FOUND` to `PASS`, the missing-document risk derived from it stays in the
queue until it is dismissed separately.
The full test run also found a stale phase-0 test that expected `tenderlens eval` to be a stub and
therefore started a real evaluation (hours); it now checks that no command is a placeholder.

## ADR-042: Batched judgments for call-limited keys
Per-item judging costs about 13 model calls per bid (4 compliance, 7 scoring, prices and dates,
risk review). The free Gemini tier on the key in use allows about 20 requests per day per model, so
even three bids did not fit one day. `TENDERLENS_BATCH_JUDGMENTS=1` (`--batch` on `run` and
`eval`) sends one call per bid for all requirements (`compliance_batch`) and one for all
criteria (`score_batch`): **4 calls per bid** (with prices/dates and risk review), plus 1 for the
criteria and 1 for the memo. Three bids need 14 calls, seven need 30.
- It is off by default: the per-item path is the spec's design (one criterion at a time) and the
  one the eval gates were set for. The batched path is an opt-in trade of some focus for calls.
- Each call sends the **whole bid** (no retrieval), which also makes `NOT_FOUND` believable
  without a second pass; input tokens per bid rise, calls fall.
- Validation is the same as per item, plus: exactly one result per requirement or criterion (a
  missing, duplicate or unknown id is a repair message), and per-item quote and score checks with
  the item id in the message. If repair is exhausted every item of the call is `NEEDS_REVIEW`
  with the errors: fail visible, not partial guesses.
- First live run (3 demo bids, Gemini 2.5 Flash): the Arabic scan's scoring answer was cut off at
  the 4096-token output limit three times (all seven scores went to review). Fixed by raising
  the default limit to 8192 and asking for one or two single-line quotes; `score_batch` is v2.
- Measured live: see `docs/EVALS.md`. Seven bids at 30 calls still exceed one model's daily free
  quota; the provider chain can add sibling models, each with its own quota (ADR-030).
Also fixed on the way: a run that printed an error line containing Arabic crashed on a legacy
Windows console encoding after the results were stored; the CLI now replaces unencodable
characters.

## ADR-043: Hosted demo on Streamlit Community Cloud, behind a passcode
The owner asked for a deployment. The spec puts cloud deployment and authentication out of scope,
so this is a **deviation**, kept as small as possible: the UI only, on a free host, for showing the
synthetic demo (`docs/DEPLOY.md`). Hugging Face Docker Spaces was considered and set aside because
new accounts appear to need a paid plan for it; paid container hosts would cost money.
- `streamlit_app.py` puts the packages on the path, copies host secrets into the environment and
  **refuses to start with a model key and no passcode**.
- `TENDERLENS_UI_PASSCODE` is one shared passcode compared in constant time. It is not
  authentication: no users, no roles, no lockout beyond a one-second delay. Officer names are still
  typed.
- A **Load the demo tender** button (shared code with `tenderlens demo`, `tenderlens/demo.py`)
  generates and reads the synthetic documents, because a new host has no data.
- `packages.txt` installs Tesseract (Arabic and English) and the DejaVu font the generator needs.
- Storage is the host's local disk and is lost on restart.

## ADR-044: A GitHub Actions check on Linux
The development machine's Windows Application Control policy began blocking the project's Python
interpreter, so nothing could be run locally. `.github/workflows/check.yml` runs ruff, mypy,
pytest and the offline demo on every push, on Ubuntu with the packages in `packages.txt`: the same
system the hosted app uses. It needs no secrets and has read-only permission on the repository.

## Deviations from the spec (phase 9)
- **Extra command:** `tenderlens demo` (and `make demo`), to meet "a new user runs the demo in
  under 10 minutes".
- **Screenshots are 800 px wide JPEGs** captured from the built-in browser (`docs/img/`).
- **Dockerfile** now copies `evals/` and `data/` so `demo` and `eval` work in the image; the image
  has not been built here (no Docker in this environment).
- **README and docs state limits plainly:** no real-model numbers on the full set, no timing with
  real officers, scores are the weak point.

## Deviations from the spec (phase 8)
- **New files:** `evals/metrics.py` (pure metric functions) and `evals/report.py`; the spec lists
  `evals/run.py`, `thresholds.yaml` and `generate.py`.
- **`tenderlens eval` imports `evals/`, which sits at the repository root**, so it must be run
  from there (`make eval` does).
- **Gated metrics fail when unmeasurable** (ADR-039), so a subset without failing items or
  injections cannot pass the gate by accident.
- **Online evaluation of all 40 bids needs about 530 model calls**; the free tier of the key in
  use allows about 20 per day per model (ADR-030). See `docs/EVALS.md` for what has and has not
  been measured online.
- **Routing rule added** (ADR-040).

## Deviations from the spec (phase 7)
- **New file:** `core/service.py` (the spec names a shared service layer but not a module).
- **Extra endpoint:** `POST /findings/{id}/approve` (spec §13.7 needs approval; §14 lists only override).
- **Pipeline:** `run_evaluation` takes an optional `progress` callback and `prepare_criteria` builds
  the criteria alone, so they can be edited before bids are evaluated (spec §13.2).
- **Makefile:** `make api` uses `--factory tenderlens.api.app:create_app` (no import-time database).
- **Criteria editing is limited** as described in ADR-036.
- **Not tested by click:** the file-upload widget (harness limit); a real browser pass is part of
  the phase 9 screenshots.

## Deviations from the spec (phase 6)
- **New files not in the spec's layout:** `core/verify/award.py` (spec lists the guard under the
  memo step; it lives with the other verifiers), `core/aggregate.py` is as specified.
- **Two extra prompts** (`bid_facts`, `risk_review`) besides `memo_summary`; the spec names the
  risk reviewer and memo drafter but not a separate fact-reading prompt (ADR-033).
- **Domain model change:** `RiskFlag.review_reasons` added (a risk can wait for review for the
  same reasons a finding can).
- **Memo is generated by `report`, not inside `run`** (ADR-035).
- **Totals include pending scores** (ADR-032); not asked, so the stricter alternative stays open.
- **`run` now also performs the risk step**; `PROMPTS_USED`, call counts in the existing pipeline
  test and the stored run payload (`prices`) changed accordingly.
- **Test inputs:** the award-guard test sentences are short phrases typed in the test (they must
  contain the banned words, which the generator's bids never do). Everything else derives from the
  generator or its ground truth (the false-positive test runs the guard over every generated page).

## Deviations from the spec (phase 5)
- **New files not in the spec's layout:** `core/retrieval.py`, `core/routing.py`,
  `core/steps/schemas.py` (what the LLM returns) and `core/steps/offline.py`.
- **LLM-facing schemas are not the domain models** (`ComplianceAnswer`, `ScoreAnswer`,
  `CriteriaDraft`): ids, status, citation verification and review reasons belong to the code, never
  to the model. They are still parsed with `with_structured_output()`.
- **Domain models changed:** `ComplianceFinding.verdict` and `ScoreFinding.score` may be `None`
  (no valid answer, always `NEEDS_REVIEW`); `CriteriaSet.bid_deadline` added.
- **Retrieval unit is the page** (ADR-024); a second whole-bid pass guards `NOT_FOUND` (ADR-025).
- **Two routing rules beyond spec §6.11** (ADR-026).
- **Citation repair is 1, general repair 2** (spec §6.7 vs §8.3).
- **Provider chain entries `provider:model`, `llm_max_calls_per_minute`, 429 handling** (ADR-030),
  and `check_same_thread=False` on SQLite (ADR-028).
- **`tenderlens run`** implemented (`--online/--offline`, `--rebuild-criteria`); `report` is phase 6.
- **Machine sleep:** this machine suspends during long runs (one bid took 56 minutes of wall
  clock; the audit trail shows a single call stalled and one retry after "server disconnected").
  Not a code defect; run long jobs with sleep disabled.

## Deviations from the spec (phase 4)
- **New files not in the spec's layout:** `llm/fake.py` (offline and scripted models),
  `llm/prompting.py` (prompt loader and manifest; the spec's `llm/prompts/` holds the files),
  `llm/healthcheck.py` and `llm/checks.py` (the `licence_check` task and `tenderlens llm check`).
- **New CLI command:** `tenderlens llm check [FILE] --online/--offline`. It is the live smoke test,
  kept out of pytest because a test that needs an API key can only pass by being skipped on
  machines without one.
- **Config:** `gemini_model` default changed to `gemini-2.5-flash` (the `.env` you copied still
  pins `gemini-2.5-pro`, which hits the quota error above). Provider secrets are read from the
  unprefixed names (`GOOGLE_API_KEY`, ...) as `SecretStr`, masked in output and in the run
  snapshot. An empty value in a copied `.env.example` now means "unset" (it silently broke the
  Tesseract data folder before), and the data folder falls back to `<data_dir>/tessdata`.
- **`langfuse` is optional and not installed:** the hook exists (`obs/tracing.callbacks`) and fails
  clearly if enabled without the package; it is untested against a real Langfuse server.
- **No pytest test calls a real provider.** Provider behaviour is tested with real SDK exception
  objects (openai, google-genai, httpx) and scripted models; the live path is `llm check`.
- **Scripted model answers in tests** use real values from the committed ground truth, not
  invented ones.

## Deviations from the spec (phase 3)
- **New files not in the spec's layout:** `pii/names.py` (gazetteer) and `pii/detector.py`
  (Presidio engines, per-language routing). The PII vault key column and `injection_*`/`pii_*`
  settings are new.
- **`en-core-web-sm` is now a URL dependency in `pyproject.toml`** (approved model download), so
  `uv sync` and the Dockerfile reproduce it.
- **Intake now runs the injection scan and persists risks/flags** (the spec lists the scanner as a
  separate step; running it at intake means it cannot be skipped).
- **"No PII in any LLM input in tests"** is shown at the tokenisation boundary (`vault.leaks`
  on every tokenised page and section). There is no LLM layer yet; phase 4 must call the same
  check on every prompt.
- **Phase 0 tests rewritten** to use synthetic PDFs and ground-truth values instead of the
  placeholder bytes and "X" I had written, which broke the "no invented test data" rule.
- **`uv run --no-sync`:** with a URL dependency `uv run` re-resolves and needs network; on this
  machine DNS failed intermittently, so I used `--no-sync` for the inner loop.

## Deviations from the spec (phase 2)
- **Adaptive threshold off by default** (ADR-011).
- **New files not in the spec's layout:** `core/normalise.py` (matching normalisation and bidi
  repair, shared by intake and later steps).
- **`tenderlens tender create` added** (needed to get a tender id for `ingest`); `ingest` takes
  `FILE --tender ID [--role rfp|bid] [--bid-id ID]`. The spec names the command but not its shape.
- **`python-bidi` and `numpy` are imported by `src/`.** `python-bidi` is a spec dependency
  (already declared). `numpy` is still undeclared; it is required by the listed
  `opencv-python-headless`.
- **Tesseract installed on this machine** with winget (approved), plus `ara.traineddata`
  (tessdata_fast) downloaded into `var/tessdata` (git-ignored) and wired through a local `.env`.
- **cv2 under memory pressure:** running two heavy jobs at once made `cv2.warpAffine` raise
  "Unknown C++ exception". Not a code defect; noted because tests run the OCR integration test.

## Deviations from the spec (phase 1)
- **Rasterising with PyMuPDF instead of `pdf2image`:** poppler is not installed on this Windows
  machine, and PyMuPDF (already a dependency) renders pages equally well. `pdf2image` stays in
  `pyproject.toml` (it is in the spec) but is unused so far; it will matter if Phase 2 prefers it.
- **`numpy` and `cv2` are imported directly** in `evals/synth/scan.py`. `numpy` is a required
  dependency of the listed `opencv-python-headless`, so nothing new is installed, but it is not
  declared in `pyproject.toml`. Left undeclared pending your decision.
- **Fonts:** Arabic PDFs need a TTF with Latin and Arabic glyphs. The generator auto-detects
  Arial/Tahoma (Windows) or DejaVu Sans (Linux; added to the Dockerfile as `fonts-dejavu-core`)
  and can be pointed at another with `TENDERLENS_FONT_REGULAR/BOLD`. No font is bundled.
- **Layout engine is hand-written** on the reportlab canvas, because platypus cannot shape or
  wrap Arabic correctly.
- **Dev tooling:** `evals/` is now under mypy (non-strict) and ruff; `E501` is disabled for the
  files that hold bilingual prose literals.
- **mypy 2.x** enables `disallow_untyped_calls` by default, so `evals.*` turns it off (the
  generator calls untyped PyMuPDF/reportlab).

## Deviations from the spec (phase 0)
- **Spec file name:** `SPEC.md.md` was renamed to `SPEC.md`, matching §5.
- **Build backend:** `uv_build` in `pyproject.toml` (not listed in §4). It is uv's own backend and
  a src-layout package needs one. Pinned `<0.14` to match the installed uv.
- **Extra dependencies approved by the user:** `pydantic-settings`, `pyyaml` (+ `types-PyYAML`),
  `python-multipart`, `httpx` (dev).
- **pytest plugin disabled:** `-p no:langsmith_plugin`. This machine's Windows Application Control
  policy blocks the `uuid_utils` DLL that langsmith's auto-loaded pytest plugin imports. We do not
  use langsmith test tracking. This is not a skipped test; no test is excluded.
- **mypy strict scope:** `strict = true` on `tenderlens.core.*`, `llm.*`, `pii.*` (`verify` lives under
  `core/` per §5). `store`/`obs`/`cli` use the default baseline.
- **Not yet created:** modules belonging to later phases (steps, verify, providers, OCR, PII, API,
  UI). CLI commands `ingest`, `run`, `report`, `eval` exist but exit with code 2 and a message.
- **Makefile:** written for GNU make, which is not installed on this Windows machine, so the make
  targets were not executed. The equivalent `uv run ...` commands were.

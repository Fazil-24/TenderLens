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

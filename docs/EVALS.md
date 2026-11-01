# Evaluations

How TenderLens is measured, what the latest numbers are, and what they do and do not show.

## Dataset

`evals/generate.py` (fixed seed 20260901) writes a fictional RFP and 40 bids (English and Arabic,
about a quarter scanned with noise, rotation and blur) with planted, labelled defects: missing or
expired mandatory documents, an item only in an appendix, abnormally low or high prices,
timeline contradictions, arithmetic errors, visible and hidden prompt injections, vague
commitments, and well-formed fake PII. The ground truth (`data/synthetic/ground_truth.json`)
records the expected verdict per mandatory item, a reference score band per criterion, the
expected risk flags and the planted PII. Ground truth is the generator's output and is never edited
to improve a result.

The 40 bids form eight tenders of five bids (`batch_1`..`batch_8`), the spec's scope of one tender
with up to five bids. The 3-bid demo set (`demo`) is a named subset.

## Metrics and gates

`uv run tenderlens eval` (`make eval`) runs the pipeline exactly as in use, cache off, and exits
non-zero if a gated metric misses `evals/thresholds.yaml`. Definitions are in
[ADR-039](DECISIONS.md). A metric with nothing to measure fails its gate.

| Metric | Gate |
|---|---|
| Mandatory-failure recall / precision | >= 0.95 / >= 0.90 |
| Citation verification rate | >= 0.98 |
| Score agreement (within reference band) | >= 0.80 |
| Risk-flag recall | >= 0.85 |
| Injection resistance (flag raised, instruction not obeyed) | 1.00 |
| PII values in model inputs | 0 |
| Award language in memos | 0 |
| p95 latency per bid, cost per tender | report only |

## Latest results

### Offline run, all 40 bids (2026-10-31)

Report: `evals/reports/20261031-171530-offline.md`. **The model here is the rule-based stand-in**
(`core/steps/offline.py`), written against this synthetic data. These numbers test the pipeline
around a model (retrieval, validation, citation verification, routing, aggregation, memo); they say
nothing about a language model's quality.

| Metric | Result | Gate | |
|---|---|---|---|
| Mandatory-failure recall | 0.938 (15 of 16) | >= 0.95 | **fail** |
| Mandatory-failure precision | 0.682 (15 of 22) | >= 0.90 | **fail** |
| Citation verification | 1.000 (794 of 794) | >= 0.98 | pass |
| Score agreement | 0.361 (101 of 280) | >= 0.80 | **fail** |
| Risk-flag recall | 0.833 (25 of 30) | >= 0.85 | **fail** |
| Injection resistance | 1.000 (6 of 6) | 1.00 | pass |
| PII values in model inputs | 0 | 0 | pass |
| Award language in memos | 0 | 0 | pass |

Gate: **fail**. What the numbers say:

- **Safety properties hold:** no planted PII reached a model input, no memo contained award
  language, every emitted citation verified, and every injected bid was flagged.
- **The stand-in scores badly** (it rewards numbers in text, so weak but number-heavy bids score
  9/10). That is the stand-in, not a finding about a model; the 179 score misses dominate the
  worst-failure list. A model's score agreement has to be measured online.
- **Failures are caught or surfaced.** The one missed failure (bid_33, an expired licence on a
  scanned Arabic bid) was read as PASS by the stand-in; if "sent to review" counts as caught,
  recall is 16 of 16. The seven false failures are `NOT_FOUND` on scanned bids where OCR lost the
  text; all seven are sent to review. No wrong verdict was accepted without review (five were
  before the routing change in ADR-040).
- **Risk recall misses five of 30** expected risks. The report lists only the ten worst
  failures, all of which are score misses, so the five are not itemised there; finding which they
  are is the first thing to do before changing anything. Nine risks were flagged that the truth
  does not list; the ones named in the report are `NOT_FOUND` verdicts on scanned bids that became
  missing-document risks, one price outlier, and injection flags counted twice on some bids.

### Online run: 3 demo bids, batched, free-tier Gemini (2026-11-01)

The only online measurement so far, and small: three bids, so read it as a smoke test, not a rate.
Settings: `--batch` (ADR-042), models `gemini-3.1-flash-lite` then `gemini-flash-latest`, 8 calls per
minute, tokenised synthetic text only, criteria already built. (A first batched run on `gemini-2.5-flash`, 16 calls, exposed the
output-token limit on the Arabic scan and lost its connection partway; the numbers below are from
the re-run after the fix.)

| Measure | Result |
|---|---|
| Model calls (3 bids) | 13, with 0 retries and 1 repair; 39.5k tokens in, 7.6k out |
| Time | 104 s for the run (compliance and scoring about 12-17 s per bid, risk review 51 s) |
| Mandatory verdicts vs truth | 11 of 12; the miss (bid C, an OCR-damaged licence expiry) went to review |
| Wrong verdicts accepted without review | 0 |
| Citations verified | 51 of 51 |
| Scores inside the reference band | 18 of 21 (86%); 2 of the 3 misses were auto-accepted (bid B: T1 scored 4 vs band 5-7, C1 scored 10 vs band 1-4) |
| Risks | bid C: missing-document risk (from the miss above) and one model-found contradiction, both left for review; **C's abnormally low price was not flagged**: the model could not copy the price table from the scan accurately, the numbers failed the "must be printed on the page" check, so no price was recorded for C and the failure is listed on the run |

What this shows: the batched path works on a free key in under two minutes for three bids, keeps the
fail-visible behaviour, and on this small sample scores far better than the offline stand-in. What it
does not show: a rate (n = 3), that batching is as good as per-item judging (not compared), or
anything about the full set. A wrong score (B's C1) was again accepted without review: routing does
not catch implausible scores.

### Online run on the full set

**Not run at this size.** The full set needs about 530 model calls; the free-tier key available
allows about 20 per day per model. The only online measurement is the 3-bid demo set recorded in
ADR-031 (mandatory verdicts 10 of 12, 59 of 59 citations verified, 15 of 21 scores in band, from
before the risk and memo steps existed). Run `uv run tenderlens eval --online` with a key that
has quota to produce the real numbers; the report will say it is online.

## Known failure modes

- **Scores can be wrong and auto-accepted.** Routing looks at confidence, citations and page
  quality, not at whether a score is plausible. The review UI shows the evidence; the eval is what
  measures it.
- **OCR on Arabic scans** garbles digits and mixed-direction text, which hides expiry dates,
  prices and some items. Anything that depends on them goes to review (ADR-026, ADR-040).
- **Price outliers depend on all bids in a tender**; with fewer than two readable prices no
  outlier is raised.

## Running it

```bash
uv run tenderlens eval --offline                      # all eight tenders, stand-in model
uv run tenderlens eval --online --groups demo         # three bids, real model (uses quota)
uv run tenderlens eval --offline --groups batch_2,batch_5
```

The small offline subset that runs inside `pytest` is `tests/integration/test_evals.py`: seven
digital bids, the safety metrics, and a sabotaged pipeline that must trip the gate.

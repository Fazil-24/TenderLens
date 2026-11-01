# Value case

Every figure in the baseline is an **assumption** to be replaced by measurement; nothing here has
been observed in a real procurement. The proof of concept shows the workflow is feasible and
auditable; it does not yet show the time saving.

## Baseline (assumed)

| Item | Assumption |
|---|---|
| Evaluators per tender | 3 |
| Time per tender | 2 working days each = **6 evaluator-days** |
| Work | Read the RFP and up to 5 bids, check mandatory documents, score every criterion, write the memo |
| Known problems | Scoring differs between evaluators; evidence is hard to trace afterwards; a missed expired document is found late or not at all |

## Target

Under **1 evaluator-day** of officer time per tender, with a complete audit trail, and no loss of
quality against the committee's own result. The officer's time moves from reading and tabulating to
reviewing what the system could not settle (the review queue) and approving the rest.

## Metrics and how they are defined

| Metric | Definition | Where it comes from |
|---|---|---|
| Officer time per tender | Minutes from upload to signed memo, per officer | UI session log (to be added) or stopwatch in shadow mode |
| Review-queue share | Findings needing review / all findings | Run health panel (`needs_review_pct`) |
| Mandatory-failure recall and precision | Failing items caught / actually failing; and the reverse | `tenderlens eval`, and shadow mode against the committee |
| Score agreement | Share of system scores within the committee's score band (or within 1 point of the committee's mean) | Shadow mode |
| Override rate | Overridden findings / findings the officer decided | `overrides` table |
| Citation verification | Emitted quotes found on the cited page | `tenderlens eval` |
| Inter-evaluator spread | Spread between the three human evaluators' scores for the same criterion | Committee score sheets |
| Cost per tender | Model cost (estimate stored per run) plus hosting | Run record |
| Escapes | Mandatory failures the committee finds that the system and officer both missed | Shadow mode, after award review |

Escapes are the metric that can stop the programme (see below).

## How to measure: shadow mode

Run TenderLens on real tenders **after** the committee has finished, or in parallel without showing
the committee its output. For each tender:

1. Record the committee's mandatory verdicts, scores and risks (the reference).
2. Run the pipeline; an officer clears the review queue and times themselves.
3. Compare per metric above. Keep every disagreement with its evidence; each one is labelled as a
   system error, a committee error, or a judgement call.
4. Repeat for enough tenders to say something (at least 20, across entities and languages).

The synthetic evaluation (`docs/EVALS.md`) is a regression test and a way to find failure modes
early. It is not evidence about real bids.

## Who validates

The **procurement lead** of the pilot entity owns the reference: they agree the metric definitions
and thresholds before the first tender, review each disagreement, and sign off the rollout gates.
Information security signs off the data handling (see `PRODUCTION_PATH.md`). The officer and the
committee keep the decision at every stage.

## Decision criteria

| Outcome | Criteria (to be agreed with the procurement lead before the pilot) |
|---|---|
| **Scale** | Mandatory-failure recall >= 0.95 with zero escapes over the pilot; score agreement >= 0.80; median officer time under 1 day per tender; no unreviewed PII or award-language incident; committee and officers say they would keep using it |
| **Redesign** | Quality is acceptable but time saved is small (the review queue is too large, or officers re-read everything): change thresholds, prompts, the criteria builder or the UI, and re-run the pilot |
| **Stop** | Any escape that a reasonable officer would not have caught, any PII or confidentiality incident, or no measurable time saving after one redesign |

## What the proof of concept can and cannot say

- It can show that every claim carries a verified page quote, every model call and decision is in a
  tamper-evident trail, and failures are surfaced instead of guessed. The safety checks (PII,
  citations, injections, award language) hold on the synthetic set.
- It cannot show model quality: the offline stand-in is rule-based, and the online runs so far cover
  three bids because of free-tier limits (see `EVALS.md`).
- It cannot show time saved: nothing was timed with real officers.

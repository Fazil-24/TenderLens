# Production path

What it would take to move TenderLens from a single-machine proof of concept to something a
government entity could run. None of this is built.

## Out of scope for the proof of concept

- Authentication and roles (the UI and API trust whoever reaches them; the officer name is typed)
- Multi-tenancy and per-entity isolation
- Production cloud deployment (only a passcode-protected demo of the UI is described, in
  [DEPLOY.md](DEPLOY.md); a `Dockerfile` and `Makefile` exist; the container image has not been
  built or run in this environment)
- Integration with an e-procurement system
- Concurrent tenders and concurrent officers on one tender
- An Arabic user interface (documents are Arabic and English; the UI is English)
- Retention rules, backups, high availability

## Target deployment (Azure)

| Concern | Approach |
|---|---|
| Identity | Microsoft Entra ID sign-in; roles: officer, procurement lead (approves criteria and memos), auditor (read-only), administrator. The officer name in every decision becomes the authenticated identity, not typed text |
| Network | Private endpoints only; no public ingress except through the entity's gateway; egress limited to the model endpoints in use |
| Secrets | Azure Key Vault with managed identity; no keys in `.env` |
| Tenancy | One isolated deployment, or at least a separate database and storage account, per entity; a tender's files, vault and audit chain never share a store with another entity's |
| Compute | Containers (App Service or Container Apps); stateless UI/API; workers for evaluation runs |
| Observability | Structured JSON logs to Log Analytics; Langfuse (optional hook exists) or Application Insights for traces; alerts on error rate, fallback rate, queue depth, cost |

## Models and data residency

The pipeline sends only tokenised text, but the documents are still the entity's confidential
procurement material. Options, in order of increasing control:

1. **Hosted frontier model in a UAE or in-region endpoint** with a no-training, no-retention data
   agreement.
2. **Sovereign or private deployment** of an open-weight model (the Ollama provider is wired as
   the local option; the chain is configuration).
3. **Fully local**: both OCR and the model on the entity's own hardware.

Whichever is chosen, the evaluation harness (`tenderlens eval --online`) is the gate: a model is
only adopted if it clears `evals/thresholds.yaml` on the synthetic set and on shadow-mode tenders.
Model ids and prompt versions are stored with every run, so a change is visible and comparable.

## Data and workers

- **Postgres** instead of SQLite (the storage layer is SQLModel; the URL is configuration). Keep the
  audit table append-only with database-level rules or a write-once store, and keep the hash chain.
- **Queue-based workers** for evaluation runs and OCR (today a run is synchronous and a scanned bid
  takes minutes). The pipeline is already per-bid isolated, so bids can be fanned out.
- **Blob storage** for documents, keyed by SHA-256, with retention and legal-hold rules.
- **PII vault** in a separately keyed store with its own access control and purge job.

## Information-security review checklist

- [ ] Data classification of tender documents; legal basis for processing the bidders' personal data
- [ ] Data-flow diagram reviewed (`ARCHITECTURE.md` trust boundaries)
- [ ] Model provider contract: region, retention, training use, sub-processors, incident notice
- [ ] PII handling: detection coverage tested on real document types; vault encryption and access
- [ ] Prompt-injection testing on real bids, red-team set beyond the synthetic cases
- [ ] Penetration test of UI and API; dependency and container scanning
- [ ] Secrets management; key rotation
- [ ] Access control and separation of duties (who can edit criteria, override, export)
- [ ] Audit trail: retention, export, independent verification of the hash chain
- [ ] Backup and restore tested; disaster-recovery objectives agreed
- [ ] Accessibility and Arabic UI requirements
- [ ] Records-management and freedom-of-information implications of the memo and trail

## Rollout phases and gates

| Phase | What happens | Gate to the next phase |
|---|---|---|
| 0. Hardening | Everything above that blocks a pilot: authentication, Postgres, secrets, queue, review by information security | Security sign-off; evaluation harness green on the chosen model |
| 1. **Shadow** | System runs on real tenders after (or alongside) the committee and is never shown to it; metrics in `VALUE_CASE.md` collected | At least 20 tenders; recall >= 0.95 and zero escapes; score agreement >= 0.80; no PII or award-language incident; procurement lead sign-off |
| 2. **Assisted** | Officers use TenderLens as a first pass; the committee still scores independently and compares | Override rate and officer time stable; the committee finds the evidence trail useful; no new failure mode in 10 tenders |
| 3. **Partial automation** | Items the system auto-accepts with verified text-layer evidence stop being re-read; the officer reviews the queue and samples the rest | Sampling shows auto-accepted error below an agreed ceiling; independent audit of a sample; explicit approval from the entity's accountable officer |

A human decision on every award remains in all phases. The memo never ranks and never recommends,
and that is enforced in code (`core/verify/award.py`), not by instruction alone.

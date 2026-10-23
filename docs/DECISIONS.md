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

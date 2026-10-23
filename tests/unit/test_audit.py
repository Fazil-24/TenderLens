from __future__ import annotations

import json

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from tenderlens.store import audit


def _seed(engine: Engine, n: int = 3) -> None:
    with Session(engine) as s:
        for i in range(n):
            audit.append_event(s, "tnd_1", "llm_call", {"i": i})
        s.commit()


def test_chain_links_and_verifies(engine: Engine) -> None:
    _seed(engine)
    with Session(engine) as s:
        events = audit.list_events(s, "tnd_1")
        assert [e.seq for e in events] == [1, 2, 3]
        assert events[0].prev_hash == audit.GENESIS_HASH
        assert events[1].prev_hash == events[0].hash
        assert events[0].hash == audit.sha256_hex(events[0].prev_hash + events[0].payload)
        assert json.loads(events[2].payload)["data"] == {"i": 2}
        assert audit.verify_chain(s, "tnd_1") == audit.VerifyResult(True, 3)


def test_empty_chain_verifies(engine: Engine) -> None:
    with Session(engine) as s:
        assert audit.verify_chain(s, "nothing").ok


def test_chains_are_independent_per_tender(engine: Engine) -> None:
    with Session(engine) as s:
        audit.append_event(s, "a", "x")
        audit.append_event(s, "b", "x")
        s.commit()
        assert audit.list_events(s, "b")[0].seq == 1
        assert audit.list_events(s, "b")[0].prev_hash == audit.GENESIS_HASH


def test_update_and_delete_are_blocked_by_triggers(engine: Engine) -> None:
    _seed(engine, 1)
    with engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
        conn.execute(text("UPDATE audit_events SET payload = 'x'"))
    with engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
        conn.execute(text("DELETE FROM audit_events"))


@pytest.mark.parametrize("tamper", ["payload", "hash", "delete_middle"])
def test_tampering_is_detected(engine: Engine, tamper: str) -> None:
    _seed(engine)
    # An attacker with file access can drop the triggers; the hash chain must still catch it.
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER audit_events_no_update"))
        conn.execute(text("DROP TRIGGER audit_events_no_delete"))
        if tamper == "payload":
            conn.execute(text("UPDATE audit_events SET payload = '{}' WHERE seq = 2"))
        elif tamper == "hash":
            conn.execute(text("UPDATE audit_events SET hash = 'f' WHERE seq = 3"))
        else:
            conn.execute(text("DELETE FROM audit_events WHERE seq = 2"))
    with Session(engine) as s:
        result = audit.verify_chain(s, "tnd_1")
    assert not result.ok
    assert result.broken_at_seq in {2, 3}


def test_rewritten_payload_with_recomputed_hash_breaks_next_link(engine: Engine) -> None:
    _seed(engine)
    new_payload = '{"data":{},"event_type":"forged","ts":"x"}'
    new_hash = audit.compute_hash(audit.GENESIS_HASH, new_payload)
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER audit_events_no_update"))
        conn.execute(
            text("UPDATE audit_events SET payload = :p, hash = :h WHERE seq = 1"),
            {"p": new_payload, "h": new_hash},
        )
    with Session(engine) as s:
        result = audit.verify_chain(s, "tnd_1")
    assert (result.ok, result.broken_at_seq) == (False, 2)

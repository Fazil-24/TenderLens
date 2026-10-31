"""The HTTP API (spec §14) over the same service functions: the documented endpoints end to end."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import Evaluated

from tenderlens.api.app import create_app
from tenderlens.config import Settings


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(offline=True, data_dir=tmp_path / "var")))


def _upload(client: TestClient, tender: str, path: Path, role: str, bid_id: str | None = None) -> Any:
    data = {"role": role, **({"bid_id": bid_id} if bid_id else {})}
    with path.open("rb") as handle:
        return client.post(
            f"/tenders/{tender}/documents", data=data, files={"file": (path.name, handle, "application/pdf")}
        )


def test_health_states_the_notice(client: TestClient) -> None:
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["offline"] is True
    assert "never ranks" in body["notice"]


def test_the_whole_flow_over_http(client: TestClient, synthetic_full: Path) -> None:
    tender = client.post("/tenders", json={"name": "Over HTTP"}).json()["id"]
    rfp = _upload(client, tender, synthetic_full / "rfp.pdf", "RFP")
    assert rfp.status_code == 201 and rfp.json()["pages"] == 6 and rfp.json()["bid_id"] is None
    bid = _upload(client, tender, synthetic_full / "bids" / "bid_05.pdf", "BID", "A")
    assert bid.status_code == 201 and bid.json()["bid_id"] == "A"
    again = _upload(client, tender, synthetic_full / "bids" / "bid_05.pdf", "BID", "A")
    assert again.json()["already_ingested"] is True

    run = client.post(f"/tenders/{tender}/runs", json={"offline": True})
    assert run.status_code == 201
    assert run.json()["bids"][0]["bid_id"] == "A" and run.json()["bids"][0]["status"] == "OK"

    findings = client.get(f"/tenders/{tender}/findings").json()
    assert len(findings["compliance"]) == 4 and len(findings["scores"]) == 7
    assert findings["risks"] and "never ranks" in findings["notice"]
    only_a = client.get(f"/tenders/{tender}/findings", params={"bid_id": "none"}).json()
    assert only_a["compliance"] == [] and only_a["needs_review"] == []

    target = findings["compliance"][0]
    other = "FAIL" if target["verdict"] == "PASS" else "PASS"
    refused = client.post(
        f"/findings/{target['id']}/override",
        json={"officer": "officer.one", "reason": "   ", "new_value": other},
    )
    assert refused.status_code == 422 and "reason" in refused.json()["detail"]
    missing = client.post(
        f"/findings/{target['id']}/override", json={"officer": "officer.one", "new_value": other}
    )
    assert missing.status_code == 422  # a reason is required by the schema itself
    done = client.post(
        f"/findings/{target['id']}/override",
        json={"officer": "officer.one", "reason": "checked the original", "new_value": other},
    )
    assert done.status_code == 200
    assert done.json()["status"] == "OVERRIDDEN" and done.json()["new_value"] == other
    after = client.get(f"/tenders/{tender}/findings").json()["compliance"]
    changed = next(f for f in after if f["id"] == target["id"])
    assert changed["verdict"] == other and changed["status"] == "OVERRIDDEN"

    approved = client.post(f"/findings/{findings['scores'][0]['id']}/approve", json={"officer": "officer.one"})
    assert approved.status_code == 200 and approved.json()["status"] == "APPROVED"


def test_errors_are_clear_http_errors(client: TestClient, synthetic_full: Path) -> None:
    assert client.get("/tenders/tnd_nope/findings").status_code == 404
    assert client.post("/tenders/tnd_nope/runs", json={}).status_code == 404
    assert client.post("/findings/cmp_nope/approve", json={"officer": "o"}).status_code == 404
    assert client.post("/tenders", json={"name": ""}).status_code == 422
    tender = client.post("/tenders", json={"name": "Errors"}).json()["id"]
    run = client.post(f"/tenders/{tender}/runs", json={"offline": True})
    assert run.status_code == 422 and "exactly one RFP" in run.json()["detail"]
    bad = client.post(
        f"/tenders/{tender}/documents", data={"role": "BID"},
        files={"file": ("broken.pdf", b"this is not a pdf", "application/pdf")},
    )
    assert bad.status_code == 422


def test_findings_over_http_hold_tokenised_text_only(evaluated: Evaluated, truth: dict[str, Any]) -> None:
    client = TestClient(create_app(evaluated.settings))
    body = client.get(f"/tenders/{evaluated.tender}/findings").text
    values = [i["value"] for b in ("bid_01", "bid_05", "bid_32") for i in truth["bids"][b]["pii"]]
    assert values and not [v for v in values if v in body]

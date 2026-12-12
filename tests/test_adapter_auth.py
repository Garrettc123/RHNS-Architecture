"""The governance adapter's approval override requires an authenticated, scoped reviewer."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhns_adapter.ledger import GovernanceLedger
from rhns_adapter.schemas import GateDecision
from rhns_adapter.supernova_mount import mount_into_supernova_os
from security.credentials import token_digest

T = {name: f"adapter-{name}-token-" + "q" * 40 for name in ("agent", "reviewer", "reviewer2", "foreign")}
PAYOUT = {"provider": "anthropic", "trace_id": "trace-1", "intent": "Approve payout batch",
          "raw_payload": {"id": "msg-1", "model": "m",
                          "content": [{"type": "tool_use", "name": "stripe_create_payout"}]}}


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in ("RHNS_API_TOKEN", "RHNS_API_CREDENTIALS_FILE", "RHNS_ADAPTER_TENANT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "agent", "tenant_id": "default", "token_sha256": token_digest(T["agent"]),
         "scopes": ["plan:verify"]},
        {"key_id": "reviewer", "tenant_id": "default", "token_sha256": token_digest(T["reviewer"]),
         "scopes": ["approval:decide", "audit:read"]},
        {"key_id": "reviewer2", "tenant_id": "default", "token_sha256": token_digest(T["reviewer2"]),
         "scopes": ["approval:decide"]},
        {"key_id": "foreign", "tenant_id": "tenant-b", "token_sha256": token_digest(T["foreign"]),
         "scopes": ["approval:decide", "plan:verify", "audit:read"]},
    ]}))
    app = FastAPI()
    mount_into_supernova_os(app, db_path=str(tmp_path / "ledger.sqlite"))
    test_client = TestClient(app)
    escalated = test_client.post("/v1/governance/evaluate", json=PAYOUT, headers=auth("agent"))
    assert escalated.json()["decision"] == "ESCALATE_HUMAN"
    return test_client


def auth(who):
    return {"Authorization": f"Bearer {T[who]}"}


def approve(client, who=None, reviewer_id="reviewer", verdict="APPROVE"):
    headers = auth(who) if who else {}
    return client.post("/v1/governance/approve/msg-1", headers=headers, json={
        "reviewer_id": reviewer_id, "verdict": verdict, "justification": "Checked limits"})


def test_unauthenticated_override_is_refused(client):
    assert approve(client).status_code == 401
    assert client.post("/v1/governance/evaluate", json=PAYOUT).status_code == 401
    assert client.get("/v1/governance/ledger/verify").status_code == 401


def test_reviewer_cannot_impersonate_someone_else(client):
    response = approve(client, "reviewer", reviewer_id="garrett_carrol")
    assert response.status_code == 403


def test_agent_scope_cannot_approve(client):
    assert approve(client, "agent", reviewer_id="agent").status_code == 403


def test_other_tenant_credentials_are_refused(client):
    assert approve(client, "foreign", reviewer_id="foreign").status_code == 403


def test_an_escalation_is_resolved_once(client):
    assert approve(client, "reviewer").status_code == 200
    second = approve(client, "reviewer2", reviewer_id="reviewer2", verdict="REJECT")
    assert second.status_code == 409
    verify = client.get("/v1/governance/ledger/verify", headers=auth("reviewer")).json()
    assert verify["valid"] is True and verify["entries_verified"] == 2


def test_endpoints_close_without_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("RHNS_API_CREDENTIALS", raising=False)
    monkeypatch.delenv("RHNS_API_TOKEN", raising=False)
    app = FastAPI()
    mount_into_supernova_os(app, db_path=str(tmp_path / "x.sqlite"))
    assert TestClient(app).post("/v1/governance/evaluate", json=PAYOUT).status_code == 503


def test_ledger_rejects_a_second_override_directly(tmp_path):
    ledger = GovernanceLedger(str(tmp_path / "direct.sqlite"))
    ledger.append({"id": "p", "trace_id": "t", "provider": "other", "model": "m"},
                  GateDecision.ESCALATE_HUMAN, ["financial_action"])
    ledger.record_approval_override(proposal_id="p", reviewer_id="r", verdict="APPROVE",
                                    justification="first", signature_hex="")
    with pytest.raises(ValueError):
        ledger.record_approval_override(proposal_id="p", reviewer_id="r2", verdict="REJECT",
                                        justification="second", signature_hex="")
    assert ledger.verify_chain()["entries_verified"] == 2

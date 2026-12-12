"""End-to-end approval + mount verification."""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhns_adapter.supernova_mount import mount_into_supernova_os
from security.credentials import token_digest

AGENT = "adapter-agent-token-" + "a" * 40
REVIEWER = "adapter-reviewer-token-" + "r" * 40


def test_approval_override_chain(tmp_path, monkeypatch) -> None:
    for name in ("RHNS_API_TOKEN", "RHNS_API_CREDENTIALS_FILE", "RHNS_ADAPTER_TENANT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "agent", "tenant_id": "default", "token_sha256": token_digest(AGENT),
         "scopes": ["plan:verify"]},
        {"key_id": "garrett_carrol", "tenant_id": "default", "token_sha256": token_digest(REVIEWER),
         "scopes": ["approval:decide", "audit:read"]},
    ]}))
    supernova_test_app = FastAPI()
    mount_into_supernova_os(supernova_test_app, db_path=str(tmp_path / "approval-ledger.sqlite"))
    client = TestClient(supernova_test_app)
    agent = {"Authorization": f"Bearer {AGENT}"}
    reviewer = {"Authorization": f"Bearer {REVIEWER}"}

    # 1. Submit financial action -> ESCALATE_HUMAN
    eval_resp = client.post(
        "/v1/governance/evaluate",
        headers=agent,
        json={
            "provider": "anthropic",
            "trace_id": "trace_override_001",
            "intent": "Approve payout batch",
            "confidence": 0.95,
            "raw_payload": {
                "id": "msg_override_001",
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "tool_use", "name": "stripe_create_payout", "input": {"amount": 2500}}
                ],
            },
        },
    )
    assert eval_resp.status_code == 200
    assert eval_resp.json()["decision"] == "ESCALATE_HUMAN"

    # 2. Operator approves -> appends linked ALLOW override & keeps chain valid
    app_resp = client.post(
        "/v1/governance/approve/msg_override_001",
        headers=reviewer,
        json={
            "reviewer_id": "garrett_carrol",
            "verdict": "APPROVE",
            "justification": "Verified batch against ledger and policy limits.",
        },
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["decision"] == "ALLOW"
    assert app_resp.json()["prev_hash"] == eval_resp.json()["entry_hash"]

    ver_resp = client.get("/v1/governance/ledger/verify", headers=reviewer)
    assert ver_resp.status_code == 200
    assert ver_resp.json()["valid"] is True
    assert ver_resp.json()["entries_verified"] == 2

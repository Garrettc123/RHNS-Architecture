"""End-to-end approval + mount verification."""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhns_adapter.reviewer_auth import sign_approval
from rhns_adapter.supernova_mount import mount_into_supernova_os

API_TOKEN = "api-token-0123456789abcdef0123456789ab"
REVIEWER = "garrett_carrol"
REVIEWER_SECRET = "reviewer-secret-0123456789abcdef01234"


def test_approval_override_chain(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("RHNS_API_TOKENS", raising=False)
    monkeypatch.delenv("RHNS_API_TOKENS_FILE", raising=False)
    monkeypatch.delenv("RHNS_REVIEWER_KEYS_FILE", raising=False)
    monkeypatch.setenv("RHNS_API_TOKEN", API_TOKEN)
    monkeypatch.setenv("RHNS_REVIEWER_KEYS", json.dumps({REVIEWER: REVIEWER_SECRET}))
    supernova_test_app = FastAPI()
    mount_into_supernova_os(supernova_test_app, db_path=str(tmp_path / "approval-ledger.sqlite"))
    client = TestClient(supernova_test_app)
    api_auth = {"Authorization": f"Bearer {API_TOKEN}"}

    # 1. Submit financial action -> ESCALATE_HUMAN
    eval_resp = client.post(
        "/v1/governance/evaluate",
        headers=api_auth,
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

    # 2. Authenticated reviewer signs the decision over the escalated entry -> ALLOW
    justification = "Verified batch against ledger and policy limits."
    signature = sign_approval(
        REVIEWER_SECRET,
        proposal_id="msg_override_001",
        target_entry_hash=eval_resp.json()["entry_hash"],
        reviewer_id=REVIEWER,
        verdict="APPROVE",
        justification=justification,
    )
    app_resp = client.post(
        "/v1/governance/approve/msg_override_001",
        headers={"Authorization": f"Bearer {REVIEWER_SECRET}"},
        json={
            "reviewer_id": REVIEWER,
            "verdict": "APPROVE",
            "justification": justification,
            "signature_hex": signature,
        },
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["decision"] == "ALLOW"
    assert app_resp.json()["prev_hash"] == eval_resp.json()["entry_hash"]

    ver_resp = client.get("/v1/governance/ledger/verify", headers=api_auth)
    assert ver_resp.status_code == 200
    assert ver_resp.json()["valid"] is True
    assert ver_resp.json()["entries_verified"] == 2

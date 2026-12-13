"""Signed checkpoints, tenant-scoped receipts and consistency proofs over the audit ledger."""
import copy
import json

import pytest
from fastapi.testclient import TestClient

import main
from audit.checkpoint import (
    verify_checkpoint_offline,
    verify_consistency_offline,
    verify_receipt_offline,
)
from audit.ledger import AuditLedger
from audit.merkle import leaf_hash, merkle_root
from security.credentials import token_digest
from security.rate_limit import RateLimiter
from security.signing import SignatureInvalid, b64url_encode, generate_seed

T = {name: f"{name}-token-" + "y" * 40 for name in ("agent", "ops", "b-ops")}
PLAN = {"goal": "Send quote", "actions": [
    {"action_id": "q", "operation": "send_email", "target": "lead:7", "external_effect": True}]}


@pytest.fixture
def client(monkeypatch, tmp_path):
    for name in ("VERCEL", "RHNS_API_TOKEN", "RHNS_APPROVALS_DATABASE_URL", "RHNS_SIGNING_KEY_FILE",
                 "RHNS_SIGNING_RETIRED_PUBLIC_KEYS", "RHNS_API_CREDENTIALS_FILE", "RHNS_LEDGER_ID",
                 "RHNS_ISSUER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "agent", "tenant_id": "garcar", "token_sha256": token_digest(T["agent"]),
         "scopes": ["approval:request", "plan:verify"]},
        {"key_id": "ops", "tenant_id": "garcar", "token_sha256": token_digest(T["ops"]),
         "scopes": ["approval:decide", "audit:read"]},
        {"key_id": "b-ops", "tenant_id": "tenant-b", "token_sha256": token_digest(T["b-ops"]),
         "scopes": ["audit:read"]},
    ]}))
    monkeypatch.setenv("RHNS_SIGNING_KEY", b64url_encode(generate_seed()))
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setenv("RHNS_APPROVALS_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=10_000))
    return TestClient(main.app)


def auth(who):
    return {"Authorization": f"Bearer {T[who]}"}


def activity(client, rounds=1):
    for _ in range(rounds):
        created = client.post("/approvals", json={"plan": PLAN}, headers=auth("agent")).json()
        client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
            "decision": "approve", "plan_digest": created["plan_digest"], "reason": "quote reviewed"})


def jwks(client):
    return client.get("/.well-known/jwks.json").json()


def test_checkpoint_verifies_offline_and_commits_to_the_ledger(client):
    activity(client, 2)
    response = client.get("/audit/checkpoint", headers=auth("ops"))
    assert response.status_code == 200
    claims = verify_checkpoint_offline(response.json()["checkpoint"], jwks(client))
    entries = main.ledger.entries
    assert claims["size"] == len(entries) == 4
    assert claims["root"] == merkle_root([leaf_hash(e.hash) for e in entries]).hex()
    assert claims["tip"] == entries[-1].hash and claims["ledger"] == "rhns-governance-audit"


def test_append_only_growth_is_consistent_and_provable_without_the_ledger(client):
    activity(client)
    old = client.get("/audit/checkpoint", headers=auth("ops")).json()["checkpoint"]
    activity(client, 3)
    verdict = client.post("/audit/checkpoint/verify", json={"checkpoint": old}, headers=auth("ops")).json()
    assert verdict == {"checkpoint_size": 2, "current_size": 8, "consistent": True, "reason": None,
                       "ledger": "rhns-governance-audit"}
    proof = client.get("/audit/consistency?from_size=2", headers=auth("ops")).json()
    result = verify_consistency_offline(old, proof["checkpoint"], proof["proof"], jwks(client))
    assert result == {"consistent": True, "old_size": 2, "new_size": 8, "ledger": "rhns-governance-audit"}


def test_rewritten_or_truncated_history_is_detected(client, monkeypatch):
    activity(client, 2)
    old = client.get("/audit/checkpoint", headers=auth("ops")).json()["checkpoint"]

    rewritten = AuditLedger()  # a different, internally valid history of the same length
    for index in range(4):
        rewritten.record("governance.approvals", "approval_requested", {"forged": index})
    monkeypatch.setattr(main, "ledger", rewritten)
    verdict = client.post("/audit/checkpoint/verify", json={"checkpoint": old}, headers=auth("ops")).json()
    assert verdict["consistent"] is False and verdict["reason"] == "history_rewritten"
    forged = client.get("/audit/consistency?from_size=4", headers=auth("ops")).json()
    assert verify_consistency_offline(old, forged["checkpoint"], forged["proof"], jwks(client))["consistent"] is False

    truncated = AuditLedger()
    truncated.record("m", "e", {})
    monkeypatch.setattr(main, "ledger", truncated)
    verdict = client.post("/audit/checkpoint/verify", json={"checkpoint": old}, headers=auth("ops")).json()
    assert verdict["consistent"] is False and verdict["reason"] == "ledger_truncated"


def test_tampered_live_chain_fails_closed(client):
    activity(client)
    main.ledger.entries[0].payload["tenant_id"] = "tenant-b"  # edit without re-hashing
    assert client.get("/audit/checkpoint", headers=auth("ops")).status_code == 503


def test_receipts_are_tenant_scoped_and_self_verifying(client):
    activity(client)
    decided = next(e for e in main.ledger.entries if e.event == "approval_decided")
    receipt = client.get(f"/audit/receipts/{decided.index}", headers=auth("ops"))
    assert receipt.status_code == 200
    result = verify_receipt_offline(receipt.json(), jwks(client))
    assert result["valid"] is True and result["event"] == "approval_decided"
    assert client.get(f"/audit/receipts/{decided.index}", headers=auth("b-ops")).status_code == 404
    assert client.get("/audit/receipts/999", headers=auth("ops")).status_code == 404

    tampered = copy.deepcopy(receipt.json())
    tampered["entry"]["payload"]["decision"] = "rejected"
    with pytest.raises(SignatureInvalid) as error:
        verify_receipt_offline(tampered, jwks(client))
    assert error.value.code == "entry_hash_mismatch"
    tampered = copy.deepcopy(receipt.json())
    tampered["inclusion"]["proof"][0] = "00" * 32
    with pytest.raises(SignatureInvalid) as error:
        verify_receipt_offline(tampered, jwks(client))
    assert error.value.code == "proof_invalid"


def test_entries_without_a_tenant_are_not_receiptable(client):
    main.ledger.record("legacy", "event", {"status": "approved"})
    assert client.get("/audit/receipts/0", headers=auth("ops")).status_code == 404


def test_bad_inputs(client, monkeypatch):
    activity(client)
    assert client.get("/audit/consistency?from_size=99", headers=auth("ops")).status_code == 422
    bad = client.post("/audit/checkpoint/verify", json={"checkpoint": "a.b.c"}, headers=auth("ops"))
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "checkpoint_invalid"
    token = client.get("/audit/checkpoint", headers=auth("ops")).json()["checkpoint"]
    monkeypatch.setenv("RHNS_LEDGER_ID", "another-ledger")
    foreign = client.post("/audit/checkpoint/verify", json={"checkpoint": token}, headers=auth("ops"))
    assert foreign.status_code == 422 and foreign.json()["detail"]["code"] == "checkpoint_foreign"


def test_checkpoints_need_a_signing_key(client, monkeypatch):
    monkeypatch.delenv("RHNS_SIGNING_KEY")
    response = client.get("/audit/checkpoint", headers=auth("ops"))
    assert response.status_code == 503 and response.json()["detail"]["code"] == "signing_unavailable"
    assert client.get("/.well-known/jwks.json").json() == {"keys": []}


def test_audit_routes_require_audit_scope(client):
    assert client.get("/audit/checkpoint", headers=auth("agent")).status_code == 403
    assert client.get("/audit/checkpoint").status_code == 401

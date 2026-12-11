"""Operator CLI: credential and key minting, offline verification, consistency-checked anchoring."""
import json

import pytest
from fastapi.testclient import TestClient

import main
from audit.ledger import AuditLedger
from security.credentials import CredentialRegistry, authenticate_token, token_digest
from security.rate_limit import RateLimiter
from security.signing import Keyring, SignatureInvalid, b64url_decode
from tools import rhns_control

OPS = "cli-ops-token-" + "c" * 40
AGENT = "cli-agent-token-" + "c" * 40
PLAN = {"goal": "Publish review reply", "actions": [
    {"action_id": "p", "operation": "publish", "target": "review:3", "external_effect": True}]}


@pytest.fixture
def api(monkeypatch, tmp_path):
    for name in ("VERCEL", "RHNS_API_TOKEN", "RHNS_API_CREDENTIALS_FILE", "RHNS_APPROVALS_DATABASE_URL",
                 "RHNS_SIGNING_KEY_FILE", "RHNS_SIGNING_RETIRED_PUBLIC_KEYS", "RHNS_LEDGER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "ops", "tenant_id": "garcar", "token_sha256": token_digest(OPS),
         "scopes": ["approval:decide", "audit:read"]},
        {"key_id": "agent", "tenant_id": "garcar", "token_sha256": token_digest(AGENT),
         "scopes": ["approval:request"]},
    ]}))
    monkeypatch.setenv("RHNS_SIGNING_KEY", rhns_control.new_signing_key()["RHNS_SIGNING_KEY"])
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setenv("RHNS_APPROVALS_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=10_000))
    return TestClient(main.app)


def fetcher(client):
    def fetch(path):
        response = client.get(path, headers={"Authorization": f"Bearer {OPS}"})
        assert response.status_code == 200, response.text
        return response.json()
    return fetch


def approve(client):
    created = client.post("/approvals", json={"plan": PLAN},
                          headers={"Authorization": f"Bearer {AGENT}"}).json()
    return client.post(f"/approvals/{created['request_id']}/decision",
                       headers={"Authorization": f"Bearer {OPS}"},
                       json={"decision": "approve", "plan_digest": created["plan_digest"],
                             "reason": "reply reviewed"}).json()


def test_new_credential_produces_a_working_registry_entry(monkeypatch):
    minted = rhns_control.new_credential("ops-1", "garcar", ["audit:read", "approval:decide"],
                                         "2030-01-01T00:00:00Z")
    assert minted["token"].startswith("rhns_") and len(minted["token"]) >= 40
    assert minted["registry_entry"]["token_sha256"] == token_digest(minted["token"])
    registry = json.dumps({"version": 1, "keys": [minted["registry_entry"]]})
    CredentialRegistry.from_json(registry)
    monkeypatch.delenv("RHNS_API_CREDENTIALS_FILE", raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry)
    assert authenticate_token(minted["token"]).tenant_id == "garcar"
    with pytest.raises(ValueError):
        rhns_control.new_credential("ops-1", "garcar", ["root"])


def test_new_signing_key_is_a_usable_seed():
    minted = rhns_control.new_signing_key()
    keyring = Keyring(b64url_decode(minted["RHNS_SIGNING_KEY"]))
    assert keyring.active_kid == minted["kid"]


def test_offline_grant_verification(api):
    decision = approve(api)
    jwks = api.get("/.well-known/jwks.json").json()
    result = rhns_control.verify_grant(decision["grant"]["token"], PLAN, jwks)
    assert result["valid"] is True and result["offline_only"] is True
    with pytest.raises(SignatureInvalid):
        rhns_control.verify_grant(decision["grant"]["token"], {**PLAN, "goal": "other"}, jwks)


def test_anchor_chain_detects_a_rewritten_ledger(api, tmp_path, monkeypatch):
    anchors = tmp_path / "anchors"
    approve(api)
    first = rhns_control.anchor(fetcher(api), anchors)
    approve(api)
    second = rhns_control.anchor(fetcher(api), anchors)
    assert (first["size"], second["size"]) == (2, 4) and second["consistent_with_previous"] is True
    saved = json.loads(open(second["written"]).read())
    assert saved["previous"]["size"] == 2 and saved["claims"]["size"] == 4

    forged = AuditLedger()
    for index in range(6):
        forged.record("governance.approvals", "approval_requested", {"forged": index})
    monkeypatch.setattr(main, "ledger", forged)
    with pytest.raises(SignatureInvalid) as error:
        rhns_control.anchor(fetcher(api), anchors)
    assert error.value.code == "ledger_not_append_only"
    assert len(list(anchors.glob("checkpoint-*.json"))) == 2


def test_cli_entry_points(capsys, monkeypatch):
    assert rhns_control.main(["new-credential", "--key-id", "k", "--tenant", "t", "--scope", "audit:read"]) == 0
    assert json.loads(capsys.readouterr().out)["registry_entry"]["scopes"] == ["audit:read"]
    monkeypatch.delenv("RHNS_ANCHOR_TOKEN", raising=False)
    assert rhns_control.main(["anchor", "--url", "https://example.invalid", "--dir", "x"]) == 2
    monkeypatch.setenv("RHNS_ANCHOR_TOKEN", "t" * 40)
    assert rhns_control.main(["anchor", "--url", "http://example.com", "--dir", "x"]) == 2
    assert "https" in capsys.readouterr().err

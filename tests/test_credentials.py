"""Tenant-bound credentials: registry parsing, scopes, legacy mapping, fail-closed config."""
import json
import os

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
import main
from audit.ledger import AuditLedger
from memory.store import TENANT_ID_PATTERN as MEMORY_TENANT_PATTERN
from security import credentials
from security.credentials import (
    LEGACY_SCOPES,
    TENANT_ID_PATTERN,
    CredentialRegistry,
    authenticate_token,
    token_digest,
)

LEGACY = "0123456789abcdef0123456789abcdef"
OPS = "ops-token-" + "o" * 40
AGENT = "agent-token-" + "a" * 40
OTHER = "other-tenant-token-" + "t" * 40
PLAN = {"goal": "Review lead", "actions": [{"action_id": "a1", "operation": "read", "target": "lead:1"}]}


def key(key_id, tenant, token, scopes, **extra):
    return {"key_id": key_id, "tenant_id": tenant, "token_sha256": token_digest(token),
            "scopes": scopes, **extra}


def registry(*keys):
    return json.dumps({"version": 1, "keys": list(keys)})


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("RHNS_API_TOKEN", "RHNS_API_CREDENTIALS", "RHNS_API_CREDENTIALS_FILE",
                 "RHNS_LEGACY_TENANT_ID", "VERCEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setattr(main, "ledger", AuditLedger())
    main.rate_limiter.reset()
    api_main.rate_limiter.reset()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ── principal resolution ────────────────────────────────────────────────────

def test_registry_key_resolves_tenant_and_scopes(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(
        key("ops", "garcar", OPS, ["plan:verify", "approval:decide"])))
    principal = authenticate_token(OPS)
    assert (principal.key_id, principal.tenant_id, principal.source) == ("ops", "garcar", "registry")
    assert principal.scopes == {"plan:verify", "approval:decide"}
    assert authenticate_token("x" * 40) is None


def test_legacy_token_maps_to_configured_tenant_with_limited_scopes(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", LEGACY)
    principal = authenticate_token(LEGACY)
    assert (principal.key_id, principal.tenant_id, principal.source) == ("legacy", "default", "legacy")
    assert principal.scopes == LEGACY_SCOPES
    assert "approval:decide" not in principal.scopes and "grant:redeem" not in principal.scopes
    monkeypatch.setenv("RHNS_LEGACY_TENANT_ID", "garcar")
    assert authenticate_token(LEGACY).tenant_id == "garcar"


def test_short_tokens_never_authenticate_even_if_registered(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(key("short", "t", "abc", ["plan:verify"])))
    assert authenticate_token("abc") is None


def test_disabled_and_expired_keys_are_rejected(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(
        key("off", "t", OPS, ["plan:verify"], disabled=True),
        key("old", "t", AGENT, ["plan:verify"], not_after="2020-01-01T00:00:00Z"),
        key("new", "t", OTHER, ["plan:verify"], not_after="2999-01-01T00:00:00+00:00"),
    ))
    assert authenticate_token(OPS) is None
    assert authenticate_token(AGENT) is None
    assert authenticate_token(OTHER).key_id == "new"


def test_inactive_registry_key_does_not_fall_back_to_equal_legacy_token(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", OPS)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(
        key("revoked", "t", OPS, ["plan:verify"], disabled=True)))
    assert authenticate_token(OPS) is None


def test_registry_entry_wins_over_identical_legacy_token(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", OPS)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(key("ops", "garcar", OPS, ["audit:read"])))
    assert authenticate_token(OPS).scopes == {"audit:read"}


@pytest.mark.parametrize("document", [
    "not json",
    json.dumps([]),
    json.dumps({"version": 2, "keys": []}),
    json.dumps({"version": True, "keys": []}),
    json.dumps({"version": 1, "keys": [], "extra": 1}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"], "role": "x"}),
    registry({"key_id": "bad id", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"]}),
    registry({"key_id": "k", "tenant_id": "bad tenant", "token_sha256": "0" * 64, "scopes": ["plan:verify"]}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "ABC", "scopes": ["plan:verify"]}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": []}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["root"]}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"], "disabled": "no"}),
    registry({"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"],
              "not_after": "2027-01-01T00:00:00"}),
    registry(key("k", "t", OPS, ["plan:verify"]), key("k", "u", AGENT, ["plan:verify"])),
    registry(key("k1", "t", OPS, ["plan:verify"]), key("k2", "u", OPS, ["plan:verify"])),
])
def test_malformed_registry_closes_every_protected_endpoint(monkeypatch, document):
    monkeypatch.setenv("RHNS_API_TOKEN", LEGACY)  # legacy must NOT keep working
    monkeypatch.setenv("RHNS_API_CREDENTIALS", document)
    client = TestClient(main.app)
    response = client.post("/reason", json=PLAN, headers=bearer(LEGACY))
    assert response.status_code == 503
    assert "k1" not in response.text and "token" not in response.json()["detail"].lower()
    assert TestClient(api_main.app).post("/run", json={"goal": "x"}, headers=bearer(LEGACY)).status_code == 503
    assert credentials.summary()["state"] == "misconfigured"
    assert main.root()["capabilities"]["authentication_configured"] is False


def test_inline_and_file_sources_together_are_rejected(monkeypatch, tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(registry(key("ops", "t", OPS, ["plan:verify"])))
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(key("ops", "t", OPS, ["plan:verify"])))
    monkeypatch.setenv("RHNS_API_CREDENTIALS_FILE", str(path))
    assert TestClient(main.app).post("/reason", json=PLAN, headers=bearer(OPS)).status_code == 503


def test_registry_file_is_reloaded_when_it_changes(monkeypatch, tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(registry(key("ops", "t", OPS, ["plan:verify"])))
    monkeypatch.setenv("RHNS_API_CREDENTIALS_FILE", str(path))
    assert authenticate_token(OPS).key_id == "ops"
    path.write_text(registry(key("ops", "t", OPS, ["plan:verify"], disabled=True), key("agent", "t", AGENT, ["plan:verify"])))
    os.utime(path, ns=(10**18, 10**18))  # force a distinct mtime on fast filesystems
    assert authenticate_token(OPS) is None
    assert authenticate_token(AGENT).key_id == "agent"


def test_unreadable_registry_file_closes_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("RHNS_API_CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    assert TestClient(main.app).post("/reason", json=PLAN, headers=bearer(OPS)).status_code == 503


def test_empty_registry_without_legacy_is_not_configured(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry())
    assert TestClient(main.app).post("/reason", json=PLAN, headers=bearer(OPS)).status_code == 503
    assert credentials.summary()["state"] == "not_configured"


# ── HTTP semantics ──────────────────────────────────────────────────────────

def test_scope_is_enforced_with_403(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(
        key("reader", "garcar", OPS, ["audit:read"]),
        key("diag", "garcar", AGENT, ["diagnostic:run"]),
    ))
    response = TestClient(main.app).post("/reason", json=PLAN, headers=bearer(OPS))
    assert response.status_code == 403 and "plan:verify" in response.json()["detail"]
    assert len(main.ledger.entries) == 0
    diag = TestClient(api_main.app)
    assert diag.post("/run", json={"goal": "fire causes smoke"}, headers=bearer(OPS)).status_code == 403
    assert diag.post("/run", json={"goal": "fire causes smoke"}, headers=bearer(AGENT)).status_code == 200


def test_reason_audits_the_tenant_from_the_credential(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(
        key("agent-a", "tenant-a", AGENT, ["plan:verify"]),
        key("agent-b", "tenant-b", OTHER, ["plan:verify"]),
    ))
    client = TestClient(main.app)
    first = client.post("/reason", json=PLAN, headers=bearer(AGENT)).json()
    second = client.post("/reason", json=PLAN, headers=bearer(OTHER)).json()
    assert (first["tenant_id"], second["tenant_id"]) == ("tenant-a", "tenant-b")
    payloads = [entry.payload for entry in main.ledger.entries]
    assert [(p["tenant_id"], p["key_id"]) for p in payloads] == [("tenant-a", "agent-a"), ("tenant-b", "agent-b")]


def test_caller_cannot_choose_a_tenant_in_the_body(monkeypatch):
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(key("agent", "tenant-a", AGENT, ["plan:verify"])))
    response = TestClient(main.app).post("/reason", json={**PLAN, "tenant_id": "tenant-b"}, headers=bearer(AGENT))
    body = response.json()
    assert body["tenant_id"] == "tenant-a"
    assert body["verification"]["approved"] is False
    assert "PLAN-005" in [v["rule_id"] for v in body["verification"]["violations"]]


def test_capability_summary_never_contains_digests(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", LEGACY)
    monkeypatch.setenv("RHNS_LEGACY_TENANT_ID", "secret-tenant-name")
    monkeypatch.setenv("RHNS_API_CREDENTIALS", registry(key("ops", "garcar", OPS, ["plan:verify"])))
    summary = credentials.summary()
    assert summary["state"] == "registry_and_legacy" and summary["registry_keys"] == 1
    text = json.dumps(summary)
    assert token_digest(OPS) not in text and LEGACY not in text
    assert "secret-tenant-name" not in text and "garcar" not in text


def test_tenant_pattern_matches_memory_store():
    assert TENANT_ID_PATTERN.pattern == MEMORY_TENANT_PATTERN.pattern


def test_registry_size_is_bounded():
    with pytest.raises(credentials.CredentialConfigError):
        CredentialRegistry.from_json(" " * (credentials.MAX_REGISTRY_BYTES + 1))

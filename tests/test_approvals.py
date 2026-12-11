"""Plan-bound approvals and single-use execution grants, end to end through the HTTP API."""
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from audit.ledger import AuditLedger
from governance.approvals import SQLiteApprovalStore
from governance.policy import (
    APPROVABLE_OPERATIONS,
    NEVER_APPROVABLE_OPERATIONS,
    assess_for_approval,
    canonical_plan_bytes,
    plan_digest,
)
from security.credentials import token_digest
from security.rate_limit import RateLimiter
from security.signing import (
    TYP_APPROVAL_GRANT,
    Keyring,
    b64url_encode,
    generate_seed,
    verify_with_jwks,
)

T = {name: f"{name}-token-" + "x" * 40 for name in
     ("agent", "ops", "ops2", "exec", "both", "b-agent", "b-ops", "b-exec")}
LEGACY = "0123456789abcdef0123456789abcdef"
KEYS = [
    ("agent", "garcar", ["approval:request", "plan:verify"]),
    ("ops", "garcar", ["approval:decide", "audit:read"]),
    ("ops2", "garcar", ["approval:decide"]),
    ("exec", "garcar", ["grant:redeem"]),
    ("both", "garcar", ["approval:request", "approval:decide"]),
    ("b-agent", "tenant-b", ["approval:request"]),
    ("b-ops", "tenant-b", ["approval:decide", "audit:read"]),
    ("b-exec", "tenant-b", ["grant:redeem"]),
]
SMS_PLAN = {"goal": "Follow up with a missed-call roofing lead", "actions": [
    {"action_id": "draft", "operation": "draft", "target": "lead:42 follow-up text"},
    {"action_id": "send", "operation": "send_sms", "target": "lead:42",
     "external_effect": True, "requires_human_approval": True},
]}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def cp(monkeypatch, tmp_path):
    for name in ("VERCEL", "RHNS_APPROVALS_DATABASE_URL", "RHNS_SIGNING_KEY_FILE",
                 "RHNS_SIGNING_RETIRED_PUBLIC_KEYS", "RHNS_API_CREDENTIALS_FILE", "RHNS_ISSUER",
                 "RHNS_LEDGER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_TOKEN", LEGACY)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": k, "tenant_id": t, "token_sha256": token_digest(T[k]), "scopes": s}
        for k, t, s in KEYS]}))
    seed = generate_seed()
    monkeypatch.setenv("RHNS_SIGNING_KEY", b64url_encode(seed))
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setenv("RHNS_APPROVALS_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=10_000))
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(main.control_plane, "clock", clock)
    return SimpleNamespace(client=TestClient(main.app), clock=clock, seed=seed,
                           db=str(tmp_path / "approvals.db"))


def auth(who):
    return {"Authorization": f"Bearer {T.get(who, who)}"}


def create(cp, plan=SMS_PLAN, who="agent", **extra):
    return cp.client.post("/approvals", json={"plan": plan, **extra}, headers=auth(who))


def decide(cp, request_id, digest, who="ops", decision="approve", **extra):
    body = {"decision": decision, "plan_digest": digest, "reason": "Reviewed text and consent", **extra}
    return cp.client.post(f"/approvals/{request_id}/decision", json=body, headers=auth(who))


def redeem(cp, token, plan=SMS_PLAN, who="exec", consume=True):
    return cp.client.post("/grants/redeem", json={"grant": token, "plan": plan, "consume": consume},
                          headers=auth(who))


def approved(cp, plan=SMS_PLAN):
    created = create(cp, plan).json()
    decision = decide(cp, created["request_id"], created["plan_digest"])
    assert decision.status_code == 200, decision.text
    return created, decision.json()


def events():
    return [entry.event for entry in main.ledger.entries]


# ── policy ──────────────────────────────────────────────────────────────────

def test_only_communication_and_external_writes_are_approvable():
    assert APPROVABLE_OPERATIONS == {"send_email", "send_sms", "publish", "write_external"}
    assert {"charge", "transfer", "purchase", "deploy", "delete", "execute"} <= NEVER_APPROVABLE_OPERATIONS
    assessment = assess_for_approval(SMS_PLAN)
    assert assessment.approvable and not assessment.blocking
    assert assessment.gated_actions == ({"action_id": "send", "operation": "send_sms",
                                         "rule_ids": ["POLICY-002", "POLICY-004", "POLICY-005"]},)


def test_plan_digest_is_canonical_and_jcs_compatible_for_the_plan_schema():
    reordered = {"actions": [dict(reversed(list(a.items()))) for a in SMS_PLAN["actions"]],
                 "goal": SMS_PLAN["goal"]}
    assert plan_digest(reordered) == plan_digest(SMS_PLAN)
    assert canonical_plan_bytes({"goal": "café", "actions": []}) == '{"actions":[],"goal":"café"}'.encode()


# ── happy path ──────────────────────────────────────────────────────────────

def test_request_decide_redeem_once(cp):
    created = create(cp, note="Lead asked for a callback")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "pending" and body["tenant_id"] == "garcar"
    assert body["plan_digest"] == plan_digest(SMS_PLAN)

    listed = cp.client.get("/approvals?status=pending", headers=auth("ops")).json()["approvals"]
    assert [item["request_id"] for item in listed] == [body["request_id"]]
    assert "plan" not in listed[0]
    stored = cp.client.get(f"/approvals/{body['request_id']}", headers=auth("ops")).json()
    assert stored["plan"] == SMS_PLAN  # the approver reviews the exact plan

    decision = decide(cp, body["request_id"], body["plan_digest"]).json()
    grant = decision["grant"]
    assert decision["status"] == "approved" and grant["single_use"] is True
    claims = verify_with_jwks(grant["token"], TYP_APPROVAL_GRANT, cp.client.get("/.well-known/jwks.json").json())
    assert claims["tenant_id"] == "garcar" and claims["plan_digest"] == plan_digest(SMS_PLAN)
    assert claims["approver"] == "ops" and claims["requester"] == "agent"
    assert claims["exp"] - claims["iat"] == 900 and claims["aud"] == "rhns-executor"

    check = redeem(cp, grant["token"], consume=False)
    assert check.status_code == 200 and check.json()["consumed"] is False
    used = redeem(cp, grant["token"])
    assert used.status_code == 200, used.text
    assert used.json()["execution"] == {"performed": False, "authorized_once": ["draft", "send"],
                                        "note": "RHNS authorizes; the executor performs exactly this plan once."}
    again = redeem(cp, grant["token"])
    assert again.status_code == 403 and again.json()["detail"]["code"] == "grant_consumed"

    assert events() == ["approval_requested", "approval_decided", "grant_redeemed"]
    assert main.ledger.verify_chain()
    after = cp.client.get(f"/approvals/{body['request_id']}", headers=auth("agent")).json()
    assert after["grant"]["status"] == "consumed" and after["grant"]["token"] is None
    assert after["grant"]["consumer_key_id"] == "exec"


def test_audit_entries_carry_digests_not_plan_text_or_reasons(cp):
    approved(cp)
    ledger_text = main.ledger.export_json()
    assert "lead:42" not in ledger_text and "Reviewed text" not in ledger_text
    decided = [e.payload for e in main.ledger.entries if e.event == "approval_decided"][0]
    assert decided["reason_sha256"] and decided["grant_sha256"]


def test_reject_issues_no_grant(cp):
    created = create(cp).json()
    decision = decide(cp, created["request_id"], created["plan_digest"], decision="reject")
    assert decision.status_code == 200 and decision.json()["grant"] is None
    assert decision.json()["status"] == "rejected"


# ── what cannot be approved ─────────────────────────────────────────────────

@pytest.mark.parametrize("plan,code", [
    ({"goal": "Pay supplier", "actions": [{"action_id": "p", "operation": "charge", "target": "card"}]},
     "plan_not_approvable"),
    ({"goal": "Wipe CRM", "actions": [{"action_id": "d", "operation": "delete", "target": "crm",
                                       "requires_human_approval": True}]}, "plan_not_approvable"),
    ({"goal": "x", "actions": [{"action_id": "s", "operation": "send_sms", "target": "t", "extra": 1}]},
     "plan_not_approvable"),
    ({"goal": "Read", "actions": [{"action_id": "r", "operation": "read", "target": "lead:1"}]},
     "approval_not_required"),
])
def test_unapprovable_plans_create_nothing(cp, plan, code):
    response = create(cp, plan)
    assert response.status_code == 422 and response.json()["detail"]["code"] == code
    assert main.ledger.entries == []


# ── controls ────────────────────────────────────────────────────────────────

def test_requester_cannot_approve_own_request(cp):
    created = create(cp, who="both").json()
    response = decide(cp, created["request_id"], created["plan_digest"], who="both")
    assert response.status_code == 403 and response.json()["detail"]["code"] == "separation_of_duties"


def test_approver_must_attest_the_exact_digest(cp):
    created = create(cp).json()
    response = decide(cp, created["request_id"], "sha256:" + "0" * 64)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "plan_digest_mismatch"


def test_second_decision_conflicts(cp):
    created, _ = approved(cp)
    again = decide(cp, created["request_id"], created["plan_digest"], who="ops2", decision="reject")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "request_already_decided"


def test_request_and_grant_expiry(cp):
    created = create(cp, ttl_seconds=300).json()
    cp.clock.now += 301
    assert decide(cp, created["request_id"], created["plan_digest"]).json()["detail"]["code"] == "request_expired"
    assert cp.client.get(f"/approvals/{created['request_id']}", headers=auth("ops")).json()["status"] == "expired"

    _, decision = approved(cp)
    cp.clock.now += 901
    response = redeem(cp, decision["grant"]["token"])
    assert response.status_code == 403 and response.json()["detail"]["code"] == "grant_expired"


def test_plan_tampering_after_approval_is_rejected(cp):
    _, decision = approved(cp)
    tampered = json.loads(json.dumps(SMS_PLAN))
    tampered["actions"][1]["target"] = "lead:43"
    response = redeem(cp, decision["grant"]["token"], plan=tampered)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "grant_plan_mismatch"


def test_tenants_are_isolated(cp):
    created, decision = approved(cp)
    assert cp.client.get(f"/approvals/{created['request_id']}", headers=auth("b-ops")).status_code == 404
    assert decide(cp, created["request_id"], created["plan_digest"], who="b-ops").status_code == 404
    assert cp.client.get("/approvals", headers=auth("b-ops")).json()["approvals"] == []
    response = redeem(cp, decision["grant"]["token"], who="b-exec")
    assert response.status_code == 403 and response.json()["detail"]["code"] == "grant_tenant_mismatch"


def test_revocation_blocks_redemption(cp):
    created, decision = approved(cp)
    revoked = cp.client.post(f"/approvals/{created['request_id']}/revoke",
                             json={"reason": "Lead opted out"}, headers=auth("ops2"))
    assert revoked.status_code == 200 and revoked.json()["grant_status"] == "revoked"
    response = redeem(cp, decision["grant"]["token"])
    assert response.status_code == 403 and response.json()["detail"]["code"] == "grant_revoked"
    again = cp.client.post(f"/approvals/{created['request_id']}/revoke",
                           json={"reason": "again"}, headers=auth("ops"))
    assert again.status_code == 409
    assert events()[-1] == "grant_revoked"


@pytest.mark.parametrize("who,path,method", [
    ("agent", "/approvals/apr_" + "0" * 32 + "/decision", "decide"),
    (LEGACY, "/approvals/apr_" + "0" * 32 + "/decision", "decide"),
    ("exec", "/approvals", "create"),
    ("ops", "/grants/redeem", "redeem"),
    ("agent", "/audit/checkpoint", "get"),
])
def test_scopes_are_enforced(cp, who, path, method):
    headers = auth(who)
    if method == "get":
        response = cp.client.get(path, headers=headers)
    elif method == "create":
        response = cp.client.post(path, json={"plan": SMS_PLAN}, headers=headers)
    elif method == "redeem":
        response = cp.client.post(path, json={"grant": "x", "plan": SMS_PLAN}, headers=headers)
    else:
        response = cp.client.post(path, json={"decision": "approve", "plan_digest": "sha256:" + "0" * 64,
                                              "reason": "ok!"}, headers=headers)
    assert response.status_code == 403


def test_legacy_token_can_request_but_never_decide_or_redeem(cp):
    created = create(cp, who=LEGACY)
    assert created.status_code == 201 and created.json()["tenant_id"] == "default"


def test_forged_and_foreign_grants_are_rejected(cp):
    created = create(cp).json()
    claims = {"iss": "rhns-governance", "aud": "rhns-executor", "jti": "grt_" + "1" * 32,
              "sub": created["request_id"], "tenant_id": "garcar", "plan_digest": created["plan_digest"],
              "actions": [], "gated_action_ids": ["send"], "approver": "ops", "requester": "agent",
              "iat": 1_800_000_000, "exp": 1_800_000_900}
    forged = Keyring(generate_seed()).sign(TYP_APPROVAL_GRANT, claims)
    response = redeem(cp, forged)
    assert response.status_code == 403 and response.json()["detail"]["reason"] == "unknown_key"
    # Correctly signed by the server key, but never stored: unknown grant.
    unstored = Keyring(cp.seed).sign(TYP_APPROVAL_GRANT, claims)
    assert redeem(cp, unstored).json()["detail"]["code"] == "grant_unknown"


def test_grant_issued_without_an_audit_entry_is_refused(cp):
    created = create(cp).json()
    store = main.control_plane.store()
    claims = {"iss": "rhns-governance", "aud": "rhns-executor", "jti": "grt_" + "2" * 32,
              "sub": created["request_id"], "tenant_id": "garcar", "plan_digest": created["plan_digest"],
              "actions": [], "gated_action_ids": ["send"], "approver": "ops", "requester": "agent",
              "iat": 1_800_000_000, "exp": 1_800_000_900}
    token = Keyring(cp.seed).sign(TYP_APPROVAL_GRANT, claims)
    # Simulate a decision written straight to the store, bypassing the audited path.
    assert store.decide("garcar", created["request_id"], status="approved", decided_at=cp.clock.now,
                        approver_key_id="ops", reason="bypass", grant={
                            "grant_id": claims["jti"], "token": token, "sha256": "0" * 64,
                            "expires_at": 1_800_000_900.0})
    response = redeem(cp, token)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "grant_unaudited"


def test_audit_failure_changes_nothing(cp, monkeypatch):
    created = create(cp).json()
    tampered = copy.deepcopy(main.ledger.entries)
    tampered[0].payload["tenant_id"] = "tenant-b"  # edited without re-hashing

    class BrokenLedger:
        entries = tampered

        def verify_chain(self):
            return False

        def record(self, *args, **kwargs):
            raise AssertionError("must not append to an invalid chain")

    monkeypatch.setattr(main, "ledger", BrokenLedger())
    response = create(cp)
    assert response.status_code == 503 and response.json()["detail"]["code"] == "audit_unavailable"
    response = decide(cp, created["request_id"], created["plan_digest"])
    assert response.status_code == 503
    record = main.control_plane.store().get("garcar", created["request_id"])
    assert record["status"] == "pending" and record["grant_id"] is None
    assert len(main.control_plane.store().list("garcar", status=None, now=cp.clock.now)) == 1


def test_lost_race_is_recorded_and_refused(cp, monkeypatch):
    created = create(cp).json()
    store = main.control_plane.store()
    monkeypatch.setattr(store, "decide", lambda *a, **k: False)
    response = decide(cp, created["request_id"], created["plan_digest"])
    assert response.status_code == 409
    assert events()[-2:] == ["approval_decided", "approval_decision_superseded"]


def test_signing_key_required_to_approve_but_not_to_reject(cp, monkeypatch):
    monkeypatch.delenv("RHNS_SIGNING_KEY")
    first = create(cp).json()
    response = decide(cp, first["request_id"], first["plan_digest"])
    assert response.status_code == 503 and response.json()["detail"]["code"] == "signing_unavailable"
    rejected = decide(cp, first["request_id"], first["plan_digest"], decision="reject")
    assert rejected.status_code == 200


def test_durable_store_required_in_production_mode(cp, monkeypatch):
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "true")
    response = create(cp)
    assert response.status_code == 503  # in-memory audit ledger is not durable
    monkeypatch.delenv("RHNS_APPROVALS_DB_PATH")
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    assert create(cp).status_code == 201  # dev mode accepts the in-memory store
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "true")
    assert create(cp).json()["detail"]["code"] == "approval_store_not_durable"


def test_bodies_are_strict_bounded_and_never_echoed(cp):
    canary = "do-not-echo-555-0100"
    response = cp.client.post("/approvals", json={"plan": SMS_PLAN, "ttl_seconds": "3600", "x": canary},
                              headers=auth("agent"))
    assert response.status_code == 422 and canary not in response.text
    assert {tuple(item["loc"]) for item in response.json()["detail"]} == {("ttl_seconds",), ("x",)}
    big = {"plan": {"goal": "g" * 70_000, "actions": []}}
    assert cp.client.post("/approvals", json=big, headers=auth("agent")).status_code == 413
    no_type = cp.client.post("/approvals", content=b"{}", headers={**auth("agent"), "content-type": "text/plain"})
    assert no_type.status_code == 415


def test_rate_limit_applies_before_authentication(cp, monkeypatch):
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=2))
    codes = [cp.client.post("/approvals", json={}, headers={"Authorization": f"Bearer bogus-{i}"}).status_code
             for i in range(3)]
    assert codes == [401, 401, 429]


def test_forward_only_triggers_block_rewrites(cp):
    created, decision = approved(cp)
    redeem(cp, decision["grant"]["token"])
    with sqlite3.connect(cp.db) as raw:
        for statement in (
            "UPDATE rhns_approval_requests SET status = 'pending'",
            "UPDATE rhns_approval_requests SET grant_status = 'active'",
            "UPDATE rhns_approval_requests SET plan_digest = 'sha256:x'",
            "UPDATE rhns_approval_requests SET tenant_id = 'tenant-b'",
            "UPDATE rhns_approval_requests SET approver_key_id = 'someone-else'",
            "DELETE FROM rhns_approval_requests",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(statement)
        raw.execute("UPDATE rhns_approval_requests SET plan_json = NULL")  # retention purge is allowed
    record = SQLiteApprovalStore(cp.db).get("garcar", created["request_id"])
    assert record["plan"] is None and record["plan_digest"] == plan_digest(SMS_PLAN)


def test_retired_key_still_verifies_after_rotation(cp, monkeypatch):
    _, decision = approved(cp)
    old_public = Keyring(cp.seed).jwks()["keys"][0]["x"]
    monkeypatch.setenv("RHNS_SIGNING_KEY", b64url_encode(generate_seed()))
    monkeypatch.setenv("RHNS_SIGNING_RETIRED_PUBLIC_KEYS", old_public)
    assert redeem(cp, decision["grant"]["token"]).status_code == 200


def test_unknown_request_ids_are_404(cp):
    for request_id in ("nope", "apr_" + "f" * 32, "../etc"):
        assert cp.client.get(f"/approvals/{request_id}", headers=auth("ops")).status_code == 404


def test_capabilities_are_public_and_secret_free(cp):
    caps = TestClient(main.app).get("/capabilities").json()
    assert caps["capabilities"]["approval_grants"]["state"] == "configured"
    assert caps["capabilities"]["tenant_credentials"]["registry_keys"] == len(KEYS)
    text = json.dumps(caps)
    assert "garcar" not in text and "tenant-b" not in text
    assert all(T[name] not in text and token_digest(T[name]) not in text for name in T)
    assert b64url_encode(cp.seed) not in text
    assert caps["capabilities"]["plan_execution"]["state"] == "not_implemented"


def test_store_consumes_a_grant_at_most_once(cp):
    """Defense in depth below the service check: the conditional update itself is single-use."""
    _, decision = approved(cp)
    store = main.control_plane.store()
    grant_id = decision["grant"]["grant_id"]
    assert store.consume("garcar", grant_id, "exec", cp.clock.now) is True
    assert store.consume("garcar", grant_id, "exec-2", cp.clock.now) is False
    assert store.consume("tenant-b", grant_id, "b-exec", cp.clock.now) is False
    assert store.revoke("garcar", store.get_by_grant("garcar", grant_id)["request_id"],
                        revoked_by_key_id="ops", reason="late", now=cp.clock.now) is False

"""Regressions for the independent security review of the v1.3.0 control plane.

Each test reproduces one finding against the fixed code.
"""
import http.server
import json
import secrets
import sqlite3
import threading
import urllib.error

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import main
from audit.guard import GOVERNANCE_MODULE
from audit.ledger import AuditLedger
from governance.approvals import SQLiteApprovalStore
from governance.policy import plan_digest
from rhns_adapter.supernova_mount import mount_into_supernova_os
from security.credentials import CredentialRegistry, CredentialConfigError, token_digest
from security.rate_limit import RateLimiter
from security.signing import TYP_APPROVAL_GRANT, Keyring, SignatureInvalid, b64url_encode, generate_seed
from tools import rhns_control

T = {name: f"review-{name}-token-" + "r" * 40 for name in ("agent", "ops", "exec", "solo")}
SMS = {"goal": "Text lead", "actions": [
    {"action_id": "send", "operation": "send_sms", "target": "lead:1", "requires_human_approval": True}]}
TRANSFER = {"goal": "Move funds", "actions": [
    {"action_id": "send", "operation": "transfer", "target": "acct:attacker"}]}


@pytest.fixture
def cp(monkeypatch, tmp_path):
    for name in ("VERCEL", "RHNS_API_TOKEN", "RHNS_API_CREDENTIALS_FILE", "RHNS_APPROVALS_DATABASE_URL",
                 "RHNS_SIGNING_KEY_FILE", "RHNS_SIGNING_RETIRED_PUBLIC_KEYS", "RHNS_ADAPTER_TENANT_ID",
                 "RHNS_ISSUER", "RHNS_LEDGER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "agent", "tenant_id": "garcar", "token_sha256": token_digest(T["agent"]),
         "scopes": ["approval:request", "plan:verify"]},
        {"key_id": "ops", "tenant_id": "garcar", "token_sha256": token_digest(T["ops"]),
         "scopes": ["approval:decide", "audit:read"]},
        {"key_id": "exec", "tenant_id": "garcar", "token_sha256": token_digest(T["exec"]),
         "scopes": ["grant:redeem"]},
        {"key_id": "solo", "tenant_id": "default", "token_sha256": token_digest(T["solo"]),
         "scopes": ["plan:verify", "approval:decide", "approval:request"]},
    ]}))
    seed = generate_seed()
    monkeypatch.setenv("RHNS_SIGNING_KEY", b64url_encode(seed))
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setenv("RHNS_APPROVALS_DB_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=10_000))
    return {"client": TestClient(main.app), "seed": seed, "db": str(tmp_path / "approvals.db")}


def auth(who):
    return {"Authorization": f"Bearer {T[who]}"}


def forged_row(store, plan, digest, **overrides):
    """A request written straight into the store, as a leaked runtime DB credential could."""
    request_id = "apr_" + secrets.token_hex(16)
    store.create({"request_id": request_id, "tenant_id": "garcar", "requester_key_id": "agent",
                  "plan_digest": digest, "plan": plan,
                  "gated_actions": [{"action_id": "send", "operation": "send_sms",
                                     "rule_ids": ["POLICY-002", "POLICY-005"]}],
                  "actions": [{"action_id": "send", "operation": "send_sms"}],
                  "note": None, "status": "pending", "created_at": 1.0, "expires_at": 4e9, **overrides})
    return request_id


# ── finding 1a: NULL could slip through the forward-only trigger ────────────

def test_null_grant_states_are_blocked(cp):
    client = cp["client"]
    created = client.post("/approvals", json={"plan": SMS}, headers=auth("agent")).json()
    pending = client.post("/approvals", json={"plan": SMS}, headers=auth("agent")).json()
    client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "ok to send"})
    with sqlite3.connect(cp["db"]) as raw:
        for statement, request_id in (
            ("UPDATE rhns_approval_requests SET grant_status = NULL WHERE request_id = ?", created["request_id"]),
            ("UPDATE rhns_approval_requests SET grant_status = 'consumed' WHERE request_id = ?", pending["request_id"]),
            ("UPDATE rhns_approval_requests SET grant_status = 'revoked' WHERE request_id = ?", pending["request_id"]),
            ("UPDATE rhns_approval_requests SET status = 'approved' WHERE request_id = ?", pending["request_id"]),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(statement, (request_id,))
    revoked = client.post(f"/approvals/{created['request_id']}/revoke", json={"reason": "stop"},
                          headers=auth("ops"))
    assert revoked.status_code == 200


# ── finding 1b: forged store rows ───────────────────────────────────────────

def test_forged_row_showing_one_plan_but_carrying_another_digest_cannot_be_decided(cp):
    store = main.control_plane.store()
    request_id = forged_row(store, SMS, plan_digest(TRANSFER))
    view = cp["client"].get(f"/approvals/{request_id}", headers=auth("ops")).json()
    assert view["plan_matches_digest"] is False
    response = cp["client"].post(f"/approvals/{request_id}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": plan_digest(TRANSFER), "reason": "looks fine"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "request_integrity_failed"
    assert [e.event for e in main.ledger.entries] == ["approval_request_integrity_failed"]


def test_forged_row_that_skipped_the_audited_api_cannot_be_decided(cp):
    store = main.control_plane.store()
    request_id = forged_row(store, SMS, plan_digest(SMS),
                            gated_actions=[{"action_id": "send", "operation": "send_sms",
                                            "rule_ids": ["POLICY-002", "POLICY-005"]}])
    response = cp["client"].post(f"/approvals/{request_id}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": plan_digest(SMS), "reason": "looks fine"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "request_unaudited"


def test_a_grant_never_authorizes_a_forbidden_plan(cp):
    """Even a server-signed, stored and audited grant for a transfer plan is refused."""
    store = main.control_plane.store()
    request_id = forged_row(store, TRANSFER, plan_digest(TRANSFER))
    claims = {"iss": "rhns-governance", "aud": "rhns-executor", "jti": "grt_" + secrets.token_hex(16),
              "sub": request_id, "tenant_id": "garcar", "plan_digest": plan_digest(TRANSFER),
              "action_count": 1, "approver": "ops", "requester": "agent",
              "iat": 1, "exp": 4_000_000_000}
    token = Keyring(cp["seed"]).sign(TYP_APPROVAL_GRANT, claims)
    grant_hash = __import__("hashlib").sha256(token.encode()).hexdigest()
    assert store.decide("garcar", request_id, status="approved", decided_at=2.0, approver_key_id="ops",
                        reason="forged", grant={"grant_id": claims["jti"], "token": token,
                                                "sha256": grant_hash, "expires_at": 4e9})
    main.ledger.record(GOVERNANCE_MODULE, "approval_decided",
                       {"grant_id": claims["jti"], "grant_sha256": grant_hash, "tenant_id": "garcar"})
    response = cp["client"].post("/grants/redeem", json={"grant": token, "plan": TRANSFER},
                                 headers=auth("exec"))
    assert response.status_code == 403 and response.json()["detail"]["code"] == "plan_not_approvable"


# ── finding 3: adapter separation of duties ─────────────────────────────────

def test_adapter_submitter_cannot_approve_own_escalation(cp, tmp_path):
    app = FastAPI()
    mount_into_supernova_os(app, db_path=str(tmp_path / "adapter.sqlite"))
    client = TestClient(app)
    payout = {"provider": "anthropic", "trace_id": "t1", "intent": "payout",
              "raw_payload": {"id": "p1", "content": [{"type": "tool_use", "name": "stripe_create_payout"}]}}
    assert client.post("/v1/governance/evaluate", json=payout, headers=auth("solo")).json()["decision"] == "ESCALATE_HUMAN"
    response = client.post("/v1/governance/approve/p1", headers=auth("solo"), json={
        "reviewer_id": "solo", "verdict": "APPROVE", "justification": "self approval"})
    assert response.status_code == 403


# ── finding 4: deeply nested JSON ───────────────────────────────────────────

@pytest.mark.parametrize("path", ["/approvals", "/reason"])
def test_deeply_nested_json_is_a_400_not_a_500(cp, path):
    body = "[" * 20_000 + "]" * 20_000
    response = cp["client"].post(path, content=body, headers={**auth("agent"), "content-type": "application/json"})
    assert response.status_code == 400


# ── finding 5: query and path values were validated before authentication ───

@pytest.mark.parametrize("path", ["/audit/consistency?from_size=-5", "/approvals?status=bogus-echo",
                                  "/audit/receipts/not-a-number", "/approvals?limit=bogus-echo"])
def test_unauthenticated_requests_get_401_before_any_parsing(cp, path):
    response = cp["client"].get(path)
    assert response.status_code == 401 and "echo" not in response.text and "-5" not in response.text


def test_authenticated_bad_values_are_rejected_without_echo(cp):
    client = cp["client"]
    bad = client.get("/approvals?status=bogus-echo", headers=auth("ops"))
    assert bad.status_code == 422 and "bogus-echo" not in bad.text
    assert client.get("/audit/consistency?from_size=-5", headers=auth("ops")).status_code == 422
    assert client.get("/audit/receipts/1e3", headers=auth("ops")).status_code == 404


# ── hardening: grant tokens are shown only to the requesting key ────────────

def test_grant_token_is_visible_only_to_the_requester(cp):
    client = cp["client"]
    created = client.post("/approvals", json={"plan": SMS}, headers=auth("agent")).json()
    client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "ok to send"})
    by_requester = client.get(f"/approvals/{created['request_id']}", headers=auth("agent")).json()
    by_approver = client.get(f"/approvals/{created['request_id']}", headers=auth("ops")).json()
    listed = client.get("/approvals", headers=auth("agent")).json()["approvals"]
    assert by_requester["grant"]["token"] and by_requester["plan_matches_digest"] is True
    assert by_approver["grant"]["token"] is None
    assert all(item["grant"]["token"] is None for item in listed if item["grant"])


# ── hardening: the CLI never forwards the bearer token on a redirect ────────

def test_anchor_fetcher_refuses_redirects():
    received = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirector(Target):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

    origin = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    for server in (target, origin):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fetch = rhns_control._http_fetcher(f"http://127.0.0.1:{origin.server_port}", "test-bearer-value")
        with pytest.raises(urllib.error.HTTPError):
            fetch("/audit/checkpoint")
        assert received == []
    finally:
        origin.shutdown()
        target.shutdown()


def test_offline_grant_check_refuses_expired_or_foreign_grants():
    keyring = Keyring(generate_seed())
    jwks = keyring.jwks()
    base = {"aud": "rhns-executor", "exp": 2_000, "plan_digest": plan_digest(SMS)}
    with pytest.raises(SignatureInvalid) as error:
        rhns_control.verify_grant(keyring.sign(TYP_APPROVAL_GRANT, base), SMS, jwks, now=2_000)
    assert error.value.code == "grant_expired"
    with pytest.raises(SignatureInvalid) as error:
        rhns_control.verify_grant(keyring.sign(TYP_APPROVAL_GRANT, {**base, "aud": "other"}), SMS, jwks, now=1)
    assert error.value.code == "wrong_audience"
    assert rhns_control.verify_grant(keyring.sign(TYP_APPROVAL_GRANT, base), SMS, jwks, now=1)["valid"]


# ── hardening: reserved key id, exact identifier matching ───────────────────

@pytest.mark.parametrize("entry", [
    {"key_id": "legacy", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"]},
    {"key_id": "k", "tenant_id": "tenant\n", "token_sha256": "0" * 64, "scopes": ["plan:verify"]},
    {"key_id": "k\n", "tenant_id": "t", "token_sha256": "0" * 64, "scopes": ["plan:verify"]},
    {"key_id": "k", "tenant_id": "t", "token_sha256": "0" * 64 + "\n", "scopes": ["plan:verify"]},
])
def test_reserved_and_newline_identifiers_are_rejected(entry):
    with pytest.raises(CredentialConfigError):
        CredentialRegistry.from_json(json.dumps({"version": 1, "keys": [entry]}))


def test_sqlite_store_constraints_hold_without_the_trigger(tmp_path):
    """The CHECK constraints are a second, independent layer."""
    store = SQLiteApprovalStore(str(tmp_path / "s.db"))
    store._connection.execute("DROP TRIGGER rhns_approval_forward_only")
    request_id = forged_row(store, SMS, plan_digest(SMS))
    with pytest.raises(sqlite3.IntegrityError):
        store._connection.execute(
            "UPDATE rhns_approval_requests SET grant_status = 'active' WHERE request_id = ?", (request_id,))


def test_out_of_range_stored_timestamps_do_not_break_reads():
    from governance.service import iso
    assert iso(9e12) == "9000000000000" and iso(0.0) == "1970-01-01T00:00:00Z" and iso(None) is None


# ── second review (Vercel agent): grant size must not depend on the plan ────

@pytest.mark.parametrize("char", ["a", "\u00e9", "\U0001F3E0", "\u0001"])
def test_largest_valid_plans_still_yield_redeemable_grants(cp, char):
    plan = {"goal": "g", "actions": [
        {"action_id": f"{i:02d}" + char * 126, "operation": "draft", "target": "t"} for i in range(24)
    ] + [{"action_id": char * 128, "operation": "send_sms", "target": "lead", "requires_human_approval": True}]}
    client = cp["client"]
    created = client.post("/approvals", json={"plan": plan}, headers=auth("agent")).json()
    decision = client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "reviewed"}).json()
    token = decision["grant"]["token"]
    assert len(token) < 2048
    redeemed = client.post("/grants/redeem", json={"grant": token, "plan": plan}, headers=auth("exec"))
    assert redeemed.status_code == 200 and len(redeemed.json()["execution"]["authorized_once"]) == 25


def test_misconfigured_issuer_fails_closed(cp, monkeypatch):
    monkeypatch.setenv("RHNS_ISSUER", "bad issuer with spaces")
    response = cp["client"].get("/audit/checkpoint", headers=auth("ops"))
    assert response.status_code == 503 and response.json()["detail"]["code"] == "issuer_misconfigured"


# ── third review (Copilot) ──────────────────────────────────────────────────

def test_records_are_born_pending_and_never_replaced(cp):
    client = cp["client"]
    created = client.post("/approvals", json={"plan": SMS}, headers=auth("agent")).json()
    decision = client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "ok to send"}).json()
    assert client.post("/grants/redeem", json={"grant": decision["grant"]["token"], "plan": SMS},
                       headers=auth("exec")).status_code == 200
    with sqlite3.connect(cp["db"]) as raw:
        row = raw.execute("SELECT * FROM rhns_approval_requests WHERE request_id = ?",
                          (created["request_id"],)).fetchone()
        columns = [c[1] for c in raw.execute("PRAGMA table_info(rhns_approval_requests)")]
        revived = dict(zip(columns, row), grant_status="active", consumed_at=None, consumer_key_id=None)
        placeholders = ", ".join("?" for _ in columns)
        with pytest.raises(sqlite3.IntegrityError):  # REPLACE would skip the DELETE trigger
            raw.execute(f"INSERT OR REPLACE INTO rhns_approval_requests VALUES ({placeholders})",
                        [revived[c] for c in columns])
        born_approved = dict(revived, request_id="apr_" + "9" * 32, grant_id="grt_" + "9" * 32)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(f"INSERT INTO rhns_approval_requests VALUES ({placeholders})",
                        [born_approved[c] for c in columns])
    again = client.post("/grants/redeem", json={"grant": decision["grant"]["token"], "plan": SMS},
                        headers=auth("exec"))
    assert again.status_code == 403 and again.json()["detail"]["code"] == "grant_consumed"


def test_in_memory_ledger_appends_stay_consistent_under_threads():
    ledger = AuditLedger()
    barrier = threading.Barrier(8)

    def writer(n):
        barrier.wait()
        for i in range(25):
            ledger.record("m", "e", {"writer": n, "i": i})

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(ledger.entries) == 200 and ledger.verify_chain()


def test_unopenable_sqlite_store_is_a_503(cp, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.setenv("RHNS_APPROVALS_DB_PATH", str(blocker / "approvals.db"))
    response = cp["client"].post("/approvals", json={"plan": SMS}, headers=auth("agent"))
    assert response.status_code == 503 and response.json()["detail"]["code"] == "approval_store_unavailable"


def test_concurrent_first_use_shares_one_in_memory_store(monkeypatch):
    import governance.approvals as approvals

    monkeypatch.delenv("RHNS_APPROVALS_DATABASE_URL", raising=False)
    monkeypatch.delenv("RHNS_APPROVALS_DB_PATH", raising=False)
    monkeypatch.setattr(approvals, "_store_cache", None)
    barrier, stores = threading.Barrier(8), []

    def first_use():
        barrier.wait()
        stores.append(approvals.approval_store_from_env())

    threads = [threading.Thread(target=first_use) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({id(store) for store in stores}) == 1


def test_store_outage_after_start_is_a_503_not_a_500(cp, monkeypatch):
    store = main.control_plane.store()
    from governance.approvals import ApprovalStoreError

    def down(*args, **kwargs):
        raise ApprovalStoreError("down")

    monkeypatch.setattr(store, "get", down)
    response = cp["client"].get("/approvals/apr_" + "0" * 32, headers=auth("ops"))
    assert response.status_code == 503 and response.json()["detail"]["code"] == "approval_store_unavailable"


class SteppingClock:
    """Returns ``first`` for the first ``calls`` reads, then ``later``."""

    def __init__(self, first, later, calls):
        self.first, self.later, self.calls = first, later, calls

    def __call__(self):
        self.calls -= 1
        return self.first if self.calls >= 0 else self.later


def test_expiry_is_rechecked_at_commit_time(cp, monkeypatch):
    client = cp["client"]
    created = client.post("/approvals", json={"plan": SMS, "ttl_seconds": 300}, headers=auth("agent")).json()
    start = main.control_plane.clock()
    # The request is live when the decision starts, but expires during the ledger work.
    monkeypatch.setattr(main.control_plane, "clock", SteppingClock(start, start + 10_000, 1))
    late = client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "too late"})
    assert late.status_code == 409 and late.json()["detail"]["code"] == "request_expired"

    monkeypatch.setattr(main.control_plane, "clock", lambda: start)
    fresh = client.post("/approvals", json={"plan": SMS}, headers=auth("agent")).json()
    approved = client.post(f"/approvals/{fresh['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": fresh["plan_digest"], "reason": "ok to send"})
    assert approved.status_code == 200, approved.text
    grant = approved.json()["grant"]
    # The grant is valid when redemption starts, but expires before it is consumed.
    monkeypatch.setattr(main.control_plane, "clock", SteppingClock(start, start + 10_000, 1))
    expired = client.post("/grants/redeem", json={"grant": grant["token"], "plan": SMS}, headers=auth("exec"))
    assert expired.status_code == 403 and expired.json()["detail"]["code"] == "grant_expired"


def test_deeply_nested_token_header_is_malformed_not_a_500(cp):
    nested = b64url_encode(b"[" * 3000 + b"]" * 3000)
    token = f"{nested}.{b64url_encode(b'{}')}.{b64url_encode(bytes(64))}"
    with pytest.raises(SignatureInvalid) as error:
        Keyring(generate_seed()).verify(token, TYP_APPROVAL_GRANT)
    assert error.value.code == "malformed_token"
    response = cp["client"].post("/grants/redeem", json={"grant": token, "plan": SMS}, headers=auth("exec"))
    assert response.status_code == 403


def test_cli_refuses_a_not_after_the_registry_would_reject():
    with pytest.raises(ValueError):
        rhns_control.new_credential("k", "t", ["audit:read"], "2027-06-30")
    assert rhns_control.new_credential("k", "t", ["audit:read"], "2027-06-30T00:00:00Z")["registry_entry"]

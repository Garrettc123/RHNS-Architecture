"""Real PostgreSQL: migrations, least privilege, durable audit, approvals, shared rate limits.

Runs only when RHNS_TEST_POSTGRES_URL is an admin URL for a disposable database
that these tests may reset (CI provides a postgres:16 service container).
"""
import json
import os
import secrets
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import pytest

ADMIN_URL = os.getenv("RHNS_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="RHNS_TEST_POSTGRES_URL is not set")

psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from audit.checkpoint import verify_receipt_offline  # noqa: E402
from audit.postgres_ledger import PostgresAuditLedger  # noqa: E402
from governance.approvals import ApprovalStoreError, PostgresApprovalStore  # noqa: E402
from scripts.migrate_rhns_audit import migrate as migrate_audit  # noqa: E402
from scripts.migrate_rhns_control_plane import migrate as migrate_control_plane  # noqa: E402
from security.credentials import token_digest  # noqa: E402
from security.rate_limit import PostgresRateLimiter  # noqa: E402
from security.signing import b64url_encode, generate_seed  # noqa: E402

# Generated per run for the disposable test database; never a real credential.
RUNTIME_PASSWORD = secrets.token_hex(24)
T = {name: f"pg-{name}-token-" + "z" * 40 for name in ("agent", "ops", "exec")}
PLAN = {"goal": "Text a missed-call lead", "actions": [
    {"action_id": "send", "operation": "send_sms", "target": "lead:9", "requires_human_approval": True}]}


def _with_user(url, user, password):
    parts = urlsplit(url)
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, f"{user}:{password}@{host}", parts.path, parts.query, ""))


@pytest.fixture(scope="module")
def runtime_url():
    with psycopg.connect(ADMIN_URL, autocommit=True) as db:
        db.execute("DROP TABLE IF EXISTS rhns_approval_requests, rhns_rate_limits, rhns_audit_entries CASCADE")
    migrate_audit(ADMIN_URL, RUNTIME_PASSWORD, attempts=1)
    migrate_control_plane(ADMIN_URL, attempts=1)
    migrate_control_plane(ADMIN_URL, attempts=1)  # idempotent re-run
    return _with_user(ADMIN_URL, "rhns_audit_runtime", RUNTIME_PASSWORD)


def _approved_grant(store, tenant, now):
    request_id = "apr_" + secrets.token_hex(16)
    store.create({"request_id": request_id, "tenant_id": tenant, "requester_key_id": "agent",
                  "plan_digest": "sha256:" + "a" * 64, "plan": PLAN, "gated_actions": [],
                  "actions": [], "note": None, "status": "pending", "created_at": now,
                  "expires_at": now + 3600})
    grant_id = "grt_" + secrets.token_hex(16)
    assert store.decide(tenant, request_id, status="approved", decided_at=now, approver_key_id="ops",
                        reason="ok", grant={"grant_id": grant_id, "token": "t", "sha256": "s",
                                            "expires_at": now + 600})
    return request_id, grant_id


def test_runtime_role_is_least_privilege(runtime_url):
    with psycopg.connect(runtime_url, autocommit=True) as db:
        for statement in (
            "DELETE FROM rhns_approval_requests",
            "TRUNCATE rhns_approval_requests",
            "UPDATE rhns_audit_entries SET module = 'x'",
            "DELETE FROM rhns_audit_entries",
            "DROP TABLE rhns_rate_limits",
            "CREATE TABLE rhns_unexpected (id int)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(statement)


def test_null_grant_states_are_blocked_for_the_runtime_role(runtime_url):
    """Review finding 1a: NULL must not slip through three-valued logic."""
    store = PostgresApprovalStore(runtime_url)
    tenant, now = "pg-null-" + secrets.token_hex(4), time.time()
    approved_id, _ = _approved_grant(store, tenant, now)
    pending_id = "apr_" + secrets.token_hex(16)
    store.create({"request_id": pending_id, "tenant_id": tenant, "requester_key_id": "agent",
                  "plan_digest": "sha256:" + "c" * 64, "plan": PLAN, "gated_actions": [], "actions": [],
                  "note": None, "status": "pending", "created_at": now, "expires_at": now + 3600})
    with psycopg.connect(runtime_url, autocommit=True) as db:
        for statement, request_id in (
            ("UPDATE rhns_approval_requests SET grant_status = NULL WHERE request_id = %s", approved_id),
            ("UPDATE rhns_approval_requests SET grant_status = 'consumed' WHERE request_id = %s", pending_id),
            ("UPDATE rhns_approval_requests SET grant_status = 'revoked' WHERE request_id = %s", pending_id),
            ("UPDATE rhns_approval_requests SET status = 'approved' WHERE request_id = %s", pending_id),
        ):
            with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
                db.execute(statement, (request_id,))
    assert store.revoke(tenant, approved_id, revoked_by_key_id="ops", reason="stop", now=now) is True


def test_records_are_born_pending_for_the_runtime_role(runtime_url):
    now = time.time()
    with psycopg.connect(runtime_url, autocommit=True) as db:
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(
                "INSERT INTO rhns_approval_requests (request_id, tenant_id, requester_key_id, plan_digest, "
                "plan_json, gated_actions_json, actions_json, status, created_at, expires_at, decided_at, "
                "approver_key_id, decision_reason, grant_id, grant_token, grant_sha256, grant_expires_at, "
                "grant_status) VALUES (%s, 't', 'a', 'sha256:x', '{}', '[]', '[]', 'approved', %s, %s, %s, "
                "'o', 'r', %s, 'tok', 'h', %s, 'active')",
                ("apr_" + secrets.token_hex(16), now, now + 60, now, "grt_" + secrets.token_hex(16), now + 60))


def test_trigger_alone_blocks_null_paths_without_the_check_constraints(runtime_url):
    """Each layer holds by itself: drop the CHECKs (in a rolled-back transaction)."""
    store = PostgresApprovalStore(runtime_url)
    tenant, now = "pg-layer-" + secrets.token_hex(4), time.time()
    approved_id, _ = _approved_grant(store, tenant, now)
    with psycopg.connect(ADMIN_URL) as db:
        with db.transaction():
            db.execute("ALTER TABLE rhns_approval_requests DROP CONSTRAINT rhns_approval_grant_shape")
            db.execute("ALTER TABLE rhns_approval_requests "
                       "DROP CONSTRAINT rhns_approval_grant_only_when_approved")
            for statement in (
                "UPDATE rhns_approval_requests SET grant_status = NULL WHERE request_id = %s",
                "UPDATE rhns_approval_requests SET grant_status = NULL, grant_id = NULL WHERE request_id = %s",
            ):
                with pytest.raises(psycopg.errors.RaiseException):
                    with db.transaction():  # savepoint, so the outer transaction survives
                        db.execute(statement, (approved_id,))
            raise psycopg.Rollback()  # restore the constraints


def test_pool_bounds_connections_and_recovers_from_killed_connections(runtime_url):
    from security.pg_pool import ConnectionPool, PoolExhausted

    pool = ConnectionPool(runtime_url, max_size=1, max_idle=1, acquire_timeout=0.2, idle_check_after=0)
    holding, release = threading.Event(), threading.Event()

    def hold():
        with pool.transaction() as cur:
            cur.execute("SELECT 1")
            holding.set()
            release.wait(10)

    worker = threading.Thread(target=hold)
    worker.start()
    holding.wait(10)
    with pytest.raises(PoolExhausted):
        with pool.transaction():
            pass
    release.set()
    worker.join(10)

    with psycopg.connect(ADMIN_URL, autocommit=True) as db:  # the server drops every runtime connection
        db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                   "WHERE usename = 'rhns_audit_runtime' AND pid <> pg_backend_pid()")
    with pool.transaction() as cur:  # the idle check replaces the dead connection
        cur.execute("SELECT 1")
        assert cur.fetchone() == (1,)
    pool.close()


def test_forward_only_trigger_binds_even_the_table_owner(runtime_url):
    store = PostgresApprovalStore(runtime_url)
    request_id, _ = _approved_grant(store, "pg-owner-" + secrets.token_hex(4), time.time())
    with psycopg.connect(ADMIN_URL, autocommit=True) as db:
        for statement in (
            "UPDATE rhns_approval_requests SET grant_status = NULL WHERE request_id = %s",
            "UPDATE rhns_approval_requests SET status = 'pending' WHERE request_id = %s",
            "UPDATE rhns_approval_requests SET grant_status = 'revoked', grant_token = 'x' WHERE request_id = %s",
            "UPDATE rhns_approval_requests SET tenant_id = 'other' WHERE request_id = %s",
            "UPDATE rhns_approval_requests SET approver_key_id = 'mallory' WHERE request_id = %s",
            "DELETE FROM rhns_approval_requests WHERE request_id = %s",
        ):
            with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
                db.execute(statement, (request_id,))
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute("TRUNCATE rhns_approval_requests")
        db.execute("UPDATE rhns_approval_requests SET plan_json = NULL WHERE request_id = %s", (request_id,))


def test_concurrent_redemptions_and_decisions_succeed_exactly_once(runtime_url):
    store = PostgresApprovalStore(runtime_url)
    tenant, now = "pg-race-" + secrets.token_hex(4), time.time()
    _, grant_id = _approved_grant(store, tenant, now)
    pending_id = "apr_" + secrets.token_hex(16)
    store.create({"request_id": pending_id, "tenant_id": tenant, "requester_key_id": "agent",
                  "plan_digest": "sha256:" + "b" * 64, "plan": PLAN, "gated_actions": [], "actions": [],
                  "note": None, "status": "pending", "created_at": now, "expires_at": now + 3600})
    barrier, consumed, decided = threading.Barrier(16), [], []

    def consume(index):
        replica = PostgresApprovalStore(runtime_url)
        barrier.wait()
        consumed.append(replica.consume(tenant, grant_id, f"exec-{index}", time.time()))

    def decide(index):
        replica = PostgresApprovalStore(runtime_url)
        barrier.wait()
        decided.append(replica.decide(tenant, pending_id, status="rejected", decided_at=time.time(),
                                      approver_key_id=f"ops-{index}", reason="race", grant=None))

    threads = [threading.Thread(target=consume, args=(i,)) for i in range(8)]
    threads += [threading.Thread(target=decide, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert consumed.count(True) == 1 and len(consumed) == 8
    assert decided.count(True) == 1 and len(decided) == 8


def test_store_refuses_a_database_without_the_schema():
    name = "rhns_empty_" + secrets.token_hex(4)
    with psycopg.connect(ADMIN_URL, autocommit=True) as db:
        db.execute(f"CREATE DATABASE {name}")
    try:
        parts = urlsplit(ADMIN_URL)
        with pytest.raises(ApprovalStoreError):
            PostgresApprovalStore(urlunsplit((parts.scheme, parts.netloc, f"/{name}", parts.query, "")))
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as db:
            db.execute(f"DROP DATABASE {name}")


def test_rate_limit_is_shared_by_every_replica(runtime_url):
    key, barrier, allowed = "pg-rl-" + secrets.token_hex(4), threading.Barrier(4), []

    def replica():
        limiter = PostgresRateLimiter(runtime_url, per_minute=10)
        barrier.wait()
        allowed.extend(limiter.acquire(key)[0] for _ in range(10))

    threads = [threading.Thread(target=replica) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(allowed) == 40
    assert 10 <= allowed.count(True) <= 11  # 10-token bucket; at most one refill during the run


def test_rate_limit_refills_on_the_database_clock_and_cleans_up(runtime_url, monkeypatch):
    limiter = PostgresRateLimiter(runtime_url, per_minute=60)
    key = "pg-refill-" + secrets.token_hex(4)
    results = [limiter.acquire(key)[0] for _ in range(61)]
    assert results.count(True) >= 60 and results[-1] is False
    time.sleep(1.2)
    assert limiter.acquire(key)[0] is True

    with psycopg.connect(ADMIN_URL, autocommit=True) as db:
        db.execute("INSERT INTO rhns_rate_limits VALUES ('pg-stale', 1, 0)")
    monkeypatch.setattr("security.rate_limit.CLEANUP_EVERY", 1)
    limiter.acquire(key)
    with psycopg.connect(ADMIN_URL, autocommit=True) as db:
        assert db.execute("SELECT COUNT(*) FROM rhns_rate_limits WHERE bucket_key = 'pg-stale'").fetchone()[0] == 0


@pytest.fixture
def production_api(runtime_url, monkeypatch):
    for name in ("VERCEL", "RHNS_REQUIRE_PERSISTENT_AUDIT", "RHNS_APPROVALS_DB_PATH", "RHNS_API_TOKEN",
                 "RHNS_API_CREDENTIALS_FILE", "RHNS_SIGNING_KEY_FILE", "RHNS_SIGNING_RETIRED_PUBLIC_KEYS"):
        monkeypatch.delenv(name, raising=False)
    tenant = "pg-api-" + secrets.token_hex(4)
    monkeypatch.setenv("RHNS_API_CREDENTIALS", json.dumps({"version": 1, "keys": [
        {"key_id": "agent", "tenant_id": tenant, "token_sha256": token_digest(T["agent"]),
         "scopes": ["approval:request", "plan:verify"]},
        {"key_id": "ops", "tenant_id": tenant, "token_sha256": token_digest(T["ops"]),
         "scopes": ["approval:decide", "audit:read"]},
        {"key_id": "exec", "tenant_id": tenant, "token_sha256": token_digest(T["exec"]),
         "scopes": ["grant:redeem"]},
    ]}))
    monkeypatch.setenv("RHNS_SIGNING_KEY", b64url_encode(generate_seed()))
    monkeypatch.setenv("RHNS_APPROVALS_DATABASE_URL", runtime_url)
    monkeypatch.setattr(main, "ledger", PostgresAuditLedger(runtime_url))
    monkeypatch.setattr(main, "rate_limiter", PostgresRateLimiter(runtime_url, per_minute=1000))
    return TestClient(main.app)


def auth(who):
    return {"Authorization": f"Bearer {T[who]}"}


def test_full_flow_in_production_mode_on_postgres(production_api):
    client = production_api
    caps = client.get("/capabilities").json()["capabilities"]
    assert caps["approval_store"] == {"state": "configured", "backend": "postgres", "durable": True,
                                      "verified_by": caps["approval_store"]["verified_by"]}
    assert caps["audit_ledger"]["storage"] == "postgres" and caps["rate_limiting"]["scope"] == "cluster"
    assert caps["approval_grants"]["state"] == "configured"
    assert client.get("/health").status_code == 200

    reason = client.post("/reason", json={"goal": "Read lead", "actions": [
        {"action_id": "r", "operation": "read", "target": "lead:9"}]}, headers=auth("agent"))
    assert reason.status_code == 200 and reason.json()["audit"]["storage"] == "postgres"

    created = client.post("/approvals", json={"plan": PLAN}, headers=auth("agent")).json()
    decision = client.post(f"/approvals/{created['request_id']}/decision", headers=auth("ops"), json={
        "decision": "approve", "plan_digest": created["plan_digest"], "reason": "Consent on file"}).json()
    token = decision["grant"]["token"]
    first = client.post("/grants/redeem", json={"grant": token, "plan": PLAN}, headers=auth("exec"))
    second = client.post("/grants/redeem", json={"grant": token, "plan": PLAN}, headers=auth("exec"))
    assert first.status_code == 200 and second.status_code == 403

    receipt = client.get(f"/audit/receipts/{decision['audit']['index']}", headers=auth("ops")).json()
    jwks = client.get("/.well-known/jwks.json").json()
    assert verify_receipt_offline(receipt, jwks)["valid"] is True

    restarted = PostgresAuditLedger(os.environ["RHNS_APPROVALS_DATABASE_URL"])
    assert restarted.verify_chain()
    events = [e.event for e in restarted.entries if isinstance(e.payload, dict)
              and e.payload.get("request_id") == created["request_id"]]
    assert events == ["approval_requested", "approval_decided", "grant_redeemed"]

"""Per-tenant API tokens: the tenant comes from the credential, not the caller."""
import json
import multiprocessing
import os

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import api.main as api_main
import main
from audit.ledger import AuditLedger
from security import (
    RateLimiter,
    SQLiteRateLimiter,
    TokenConfigError,
    configured_tenant_count,
    load_token_registry,
    rate_limiter_from_env,
    require_principal,
)

ACME = "acme-token-0123456789abcdef0123456789"
GLOBEX = "globex-token-0123456789abcdef012345678"
TOKENS = {"acme": ACME, "globex": GLOBEX}
PLAN = {"goal": "g", "actions": [{"action_id": "a1", "operation": "read", "target": "x"}]}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _tenants(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKEN", raising=False)
    monkeypatch.setenv("RHNS_API_TOKENS", json.dumps(TOKENS))
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=60))
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=60))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ── token registry ──────────────────────────────────────────────────────────

def test_each_token_resolves_to_its_own_tenant():
    client = TestClient(api_main.app)
    for tenant, token in TOKENS.items():
        response = client.post("/run", json={"goal": "fire causes smoke"}, headers=bearer(token))
        assert response.status_code == 200
        assert response.json()["tenant_id"] == tenant


def test_tenant_cannot_be_chosen_by_the_caller():
    client = TestClient(api_main.app)
    response = client.post("/run", json={"goal": "fire causes smoke", "tenant_id": "globex"},
                           headers=bearer(ACME))
    # Extra body fields are ignored; the tenant is the token's.
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "acme"


def test_batch_and_legacy_reason_carry_the_tenant():
    client = TestClient(api_main.app, headers=bearer(GLOBEX))
    batch = client.post("/run/batch", json=["fire causes smoke"] * 2).json()
    assert {item["tenant_id"] for item in batch["results"]} == {"globex"}
    legacy = client.post("/reason", params={"goal": "fire causes smoke"}).json()
    assert legacy["result"]["tenant_id"] == "globex"


def test_unknown_token_rejected():
    response = TestClient(api_main.app).post(
        "/run", json={"goal": "x"}, headers=bearer("x" * 40))
    assert response.status_code == 401


def test_tokens_file(monkeypatch, tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"filetenant": "f" * 40}), encoding="utf-8")
    monkeypatch.delenv("RHNS_API_TOKENS")
    monkeypatch.setenv("RHNS_API_TOKENS_FILE", str(path))
    response = TestClient(api_main.app).post(
        "/run", json={"goal": "fire causes smoke"}, headers=bearer("f" * 40))
    assert response.json()["tenant_id"] == "filetenant"


def test_legacy_single_token_is_the_default_tenant(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKENS")
    monkeypatch.setenv("RHNS_API_TOKEN", "L" * 32)
    response = TestClient(api_main.app).post(
        "/run", json={"goal": "fire causes smoke"}, headers=bearer("L" * 32))
    assert response.json()["tenant_id"] == "default"


@pytest.mark.parametrize("raw", [
    "not json",
    "[]",
    "{}",
    json.dumps({"acme": "short"}),
    json.dumps({"acme": ACME, "globex": ACME}),
    json.dumps({"bad tenant!": ACME}),
    json.dumps({"acme": 12345}),
])
def test_invalid_configuration_disables_everything(monkeypatch, raw):
    monkeypatch.setenv("RHNS_API_TOKENS", raw)
    with pytest.raises(TokenConfigError):
        load_token_registry()
    assert configured_tenant_count() == 0
    # Even a token that would be valid on its own is refused: no partial config.
    response = TestClient(api_main.app).post("/run", json={"goal": "x"}, headers=bearer(ACME))
    assert response.status_code == 503


def test_both_sources_set_is_rejected(monkeypatch, tmp_path):
    path = tmp_path / "t.json"
    path.write_text(json.dumps(TOKENS), encoding="utf-8")
    monkeypatch.setenv("RHNS_API_TOKENS_FILE", str(path))
    with pytest.raises(TokenConfigError):
        load_token_registry()


def test_missing_tokens_file_is_rejected(monkeypatch, tmp_path):
    monkeypatch.delenv("RHNS_API_TOKENS")
    monkeypatch.setenv("RHNS_API_TOKENS_FILE", str(tmp_path / "absent.json"))
    with pytest.raises(TokenConfigError):
        load_token_registry()


def test_legacy_token_conflicting_with_default_tenant(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKENS", json.dumps({"default": ACME}))
    monkeypatch.setenv("RHNS_API_TOKEN", GLOBEX)
    with pytest.raises(TokenConfigError):
        load_token_registry()


def test_registry_never_holds_raw_tokens():
    registry = load_token_registry()
    flat = repr(registry)
    assert ACME not in flat and GLOBEX not in flat


def test_root_reports_tenant_count_without_names():
    body = TestClient(api_main.app).get("/").json()
    assert body["configured_tenants"] == 2
    assert "acme" not in json.dumps(body)
    assert main.root()["capabilities"]["configured_tenants"] == 2


def test_require_principal_without_any_configuration(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKENS")

    class Req:
        headers = {"authorization": f"Bearer {ACME}"}

    with pytest.raises(HTTPException) as error:
        require_principal(Req())
    assert error.value.status_code == 503


# ── tenant in the audit trail ───────────────────────────────────────────────

def test_main_reason_records_the_tenant_in_the_audit_entry(monkeypatch):
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setattr(main, "ledger", AuditLedger())
    response = TestClient(main.app).post("/reason", json=PLAN, headers=bearer(GLOBEX))
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "globex"
    assert main.ledger.entries[-1].payload["tenant_id"] == "globex"


# ── rate limits per tenant ──────────────────────────────────────────────────

def test_tenants_have_separate_budgets(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=1, clock=FakeClock()))
    client = TestClient(api_main.app)
    assert client.post("/run", json={"goal": "a"}, headers=bearer(ACME)).status_code == 200
    assert client.post("/run", json={"goal": "a"}, headers=bearer(ACME)).status_code == 429
    assert client.post("/run", json={"goal": "a"}, headers=bearer(GLOBEX)).status_code == 200


def test_authenticated_bucket_is_keyed_by_tenant(monkeypatch):
    """Header casing/padding variants of one token spend the tenant's single bucket."""
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=2, clock=FakeClock()))
    client = TestClient(api_main.app)
    codes = [client.post("/run", json={"goal": "a"},
                         headers={"Authorization": f"{scheme} {ACME}"}).status_code
             for scheme in ("Bearer", "bearer", "BEARER")]
    assert codes == [200, 200, 429]
    assert "tenant:acme" in api_main.rate_limiter._buckets


# ── shared SQLite limiter ───────────────────────────────────────────────────

def test_sqlite_limiter_blocks_then_refills(tmp_path):
    clock = FakeClock()
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=3, clock=clock)
    assert [limiter.acquire("k")[0] for _ in range(3)] == [True, True, True]
    allowed, retry = limiter.acquire("k")
    assert allowed is False and retry == pytest.approx(20.0)
    clock.now += 20
    assert limiter.acquire("k")[0] is True
    assert limiter.acquire("k", cost=4)[0] is False


def test_sqlite_limiter_is_shared_between_instances(tmp_path):
    """Two limiter objects on one file (as two worker processes would be) share buckets."""
    clock = FakeClock()
    path = str(tmp_path / "rl.db")
    first = SQLiteRateLimiter(path, per_minute=2, clock=clock)
    second = SQLiteRateLimiter(path, per_minute=2, clock=clock)
    assert first.acquire("tenant:acme")[0] is True
    assert second.acquire("tenant:acme")[0] is True
    assert first.acquire("tenant:acme")[0] is False
    assert second.acquire("tenant:acme")[0] is False
    # An in-process limiter per worker would have allowed 4 here.


def test_sqlite_limiter_clock_going_backwards_mints_nothing(tmp_path):
    clock = FakeClock()
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=1, clock=clock)
    assert limiter.acquire("k")[0] is True
    clock.now -= 3600
    assert limiter.acquire("k")[0] is False


def test_sqlite_limiter_bounds_tracked_clients(tmp_path):
    clock = FakeClock()
    limiter = SQLiteRateLimiter(str(tmp_path / "rl.db"), per_minute=1, clock=clock,
                                max_clients=3)
    for i in range(10):
        clock.now += 1
        limiter.acquire(f"k{i}")
    count = limiter._connect().execute("SELECT COUNT(*) FROM rate_buckets").fetchone()[0]
    assert count == 3


def _spend(path, n, queue):
    limiter = SQLiteRateLimiter(path, per_minute=50)
    queue.put(sum(limiter.acquire("tenant:shared")[0] for _ in range(n)))


def test_sqlite_limiter_holds_across_real_processes(tmp_path):
    """Four OS processes racing on one bucket grant exactly its capacity."""
    path = str(tmp_path / "rl.db")
    SQLiteRateLimiter(path, per_minute=50)  # create schema once
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    workers = [ctx.Process(target=_spend, args=(path, 30, queue)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    granted = sum(queue.get(timeout=5) for _ in workers)
    # 120 attempts against capacity 50; refill over the run is at most a few
    # tokens (50/min), so the total stays near 50 and far below 120.
    assert 50 <= granted <= 55


def test_rate_limiter_from_env_selects_backend(monkeypatch, tmp_path):
    monkeypatch.delenv("RHNS_RATE_LIMIT_DB", raising=False)
    assert isinstance(rate_limiter_from_env(), RateLimiter)
    monkeypatch.setenv("RHNS_RATE_LIMIT_DB", str(tmp_path / "rl.db"))
    monkeypatch.setenv("RHNS_RATE_LIMIT_PER_MINUTE", "9")
    limiter = rate_limiter_from_env()
    assert isinstance(limiter, SQLiteRateLimiter) and limiter.capacity == 9
    assert os.path.exists(tmp_path / "rl.db")

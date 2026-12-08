"""Authentication and rate limiting on the RHNS HTTP endpoints."""
import json

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
import main
from audit.ledger import AuditLedger
from security.rate_limit import RateLimiter

TOKEN = "0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", TOKEN)
    monkeypatch.delenv("RHNS_API_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    api_main.rate_limiter.reset()
    main.rate_limiter.reset()
    yield
    api_main.rate_limiter.reset()
    main.rate_limiter.reset()


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ── RateLimiter unit behaviour ───────────────────────────────────────────────

def test_token_bucket_blocks_then_refills():
    clock = FakeClock()
    limiter = RateLimiter(per_minute=3, clock=clock)
    assert [limiter.acquire("k")[0] for _ in range(3)] == [True, True, True]
    allowed, retry = limiter.acquire("k")
    assert allowed is False and retry == pytest.approx(20.0)
    clock.now += 20
    assert limiter.acquire("k")[0] is True


def test_buckets_are_per_key():
    limiter = RateLimiter(per_minute=1, clock=FakeClock())
    assert limiter.acquire("a")[0] is True
    assert limiter.acquire("a")[0] is False
    assert limiter.acquire("b")[0] is True


def test_cost_larger_than_capacity_never_allowed():
    limiter = RateLimiter(per_minute=5, clock=FakeClock())
    assert limiter.acquire("k", cost=6)[0] is False


def test_tracked_clients_are_bounded():
    limiter = RateLimiter(per_minute=1, clock=FakeClock(), max_clients=3)
    for i in range(10):
        limiter.acquire(f"k{i}")
    assert len(limiter._buckets) == 3


@pytest.mark.parametrize("value", [0, -1, 1.5, "10"])
def test_invalid_limits_rejected(value):
    with pytest.raises(ValueError):
        RateLimiter(per_minute=value)


def test_from_env(monkeypatch):
    monkeypatch.setenv("RHNS_RATE_LIMIT_PER_MINUTE", "7")
    assert RateLimiter.from_env().capacity == 7
    monkeypatch.setenv("RHNS_RATE_LIMIT_PER_MINUTE", "garbage")
    assert RateLimiter.from_env().capacity == 60


# ── api/main.py (/run) ──────────────────────────────────────────────────────

def test_run_requires_token():
    client = TestClient(api_main.app)
    response = client.post("/run", json={"goal": "fire causes smoke"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    bad = client.post("/run", json={"goal": "x"}, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


def test_run_disabled_without_configured_token(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKEN", raising=False)
    response = TestClient(api_main.app).post("/run", json={"goal": "x"}, headers=AUTH)
    assert response.status_code == 503


def test_local_auth_opt_out_ignored_on_vercel(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKEN", raising=False)
    monkeypatch.setenv("RHNS_API_AUTH_DISABLED", "true")
    client = TestClient(api_main.app)
    assert client.post("/run", json={"goal": "fire causes smoke"}).status_code == 200
    monkeypatch.setenv("VERCEL", "1")
    assert client.post("/run", json={"goal": "fire causes smoke"}).status_code == 503


def test_health_and_root_stay_public():
    client = TestClient(api_main.app)
    assert client.get("/health").status_code == 200
    assert client.get("/").json()["authentication"] == "bearer_token"


def test_run_is_rate_limited(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=2, clock=FakeClock()))
    client = TestClient(api_main.app, headers=AUTH)
    codes = [client.post("/run", json={"goal": "fire causes smoke"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    blocked = client.post("/run", json={"goal": "fire causes smoke"})
    assert int(blocked.headers["retry-after"]) >= 1


def test_failed_auth_attempts_are_rate_limited(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=2, clock=FakeClock()))
    client = TestClient(api_main.app)
    codes = [client.post("/run", json={"goal": "x"}).status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def test_batch_charges_per_goal(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=5, clock=FakeClock()))
    client = TestClient(api_main.app, headers=AUTH)
    assert client.post("/run/batch", json=["fire causes smoke"] * 4).status_code == 200
    assert client.post("/run/batch", json=["fire causes smoke"] * 2).status_code == 429
    assert client.post("/run/batch", json=["fire causes smoke"] * 6).status_code == 429


# ── main.py (/reason) ───────────────────────────────────────────────────────

def test_main_reason_is_rate_limited(monkeypatch):
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=1, clock=FakeClock()))
    client = TestClient(main.app, headers=AUTH)
    plan = {"goal": "g", "actions": [{"action_id": "a1", "operation": "read", "target": "x"}]}
    assert client.post("/reason", json=plan).status_code == 200
    blocked = client.post("/reason", json=plan)
    assert blocked.status_code == 429
    assert len(main.ledger.entries) == 1  # the blocked request wrote no audit entry


def test_main_reason_has_no_auth_opt_out(monkeypatch):
    monkeypatch.delenv("RHNS_API_TOKEN", raising=False)
    monkeypatch.setenv("RHNS_API_AUTH_DISABLED", "true")
    response = TestClient(main.app).post("/reason", content=json.dumps({}),
                                         headers={"content-type": "application/json"})
    assert response.status_code == 503


def test_main_root_reports_rate_limit():
    assert main.root()["capabilities"]["rate_limit_per_minute"] >= 1


def test_rotating_bogus_tokens_share_one_bucket(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=2, clock=FakeClock()))
    client = TestClient(api_main.app)
    codes = [
        client.post("/run", json={"goal": "x"},
                    headers={"Authorization": f"Bearer bogus-{i}"}).status_code
        for i in range(3)
    ]
    assert codes == [401, 401, 429]


def test_valid_token_gets_its_own_bucket_separate_from_failed_attempts(monkeypatch):
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=1, clock=FakeClock()))
    client = TestClient(api_main.app)
    assert client.post("/run", json={"goal": "x"},
                       headers={"Authorization": "Bearer wrong"}).status_code == 401
    # Same host, but a verified credential is bucketed by its fingerprint.
    assert client.post("/run", json={"goal": "fire causes smoke"}, headers=AUTH).status_code == 200


def test_main_reason_rotating_bogus_tokens_are_limited(monkeypatch):
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=1, clock=FakeClock()))
    client = TestClient(main.app)
    headers = {"content-type": "application/json"}
    first = client.post("/reason", content="{}", headers={**headers, "Authorization": "Bearer a"})
    second = client.post("/reason", content="{}", headers={**headers, "Authorization": "Bearer b"})
    assert (first.status_code, second.status_code) == (401, 429)

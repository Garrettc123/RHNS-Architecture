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


def test_there_is_no_auth_opt_out(monkeypatch):
    monkeypatch.setenv("RHNS_API_AUTH_DISABLED", "true")
    client = TestClient(api_main.app)
    assert client.post("/run", json={"goal": "fire causes smoke"}).status_code == 401
    monkeypatch.delenv("RHNS_API_TOKEN")
    assert client.post("/run", json={"goal": "fire causes smoke"}).status_code == 503


def test_bearer_scheme_is_case_insensitive():
    client = TestClient(api_main.app)
    for scheme in ("bearer", "BEARER", "BeArEr"):
        response = client.post("/run", json={"goal": "fire causes smoke"},
                               headers={"Authorization": f"{scheme} {TOKEN}"})
        assert response.status_code == 200, scheme
    for header in (f"Basic {TOKEN}", TOKEN, "Bearer", f"Bearer{TOKEN}"):
        assert client.post("/run", json={"goal": "x"},
                           headers={"Authorization": header}).status_code == 401, header


def test_oversized_bodies_rejected_before_parsing_or_auth():
    client = TestClient(api_main.app)
    big = "a" * (api_main.MAX_REQUEST_BYTES + 1)
    # No credentials at all: the size cap still answers first, with 413 not 401.
    assert client.post("/run", content=big, headers={"content-type": "application/json"}).status_code == 413

    def chunked():
        for _ in range(api_main.MAX_REQUEST_BYTES // 1024 + 2):
            yield b" " * 1024

    assert client.post("/run", content=chunked(), headers={"content-type": "application/json"}).status_code == 413


def test_batch_items_and_reason_context_are_bounded():
    client = TestClient(api_main.app, headers=AUTH)
    assert client.post("/run/batch", json=["a" * 2001]).status_code == 422
    assert client.post("/reason", params={"goal": "g", "context": "c" * 2001}).status_code == 422


def test_openapi_declares_bearer_security():
    spec = TestClient(api_main.app).get("/openapi.json").json()
    assert spec["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    for path in ("/run", "/run/batch", "/reason"):
        assert spec["paths"][path]["post"]["security"] == [{"HTTPBearer": []}], path
    main_spec = TestClient(main.app).get("/openapi.json").json()
    assert main_spec["paths"]["/reason"]["post"]["security"] == [{"HTTPBearer": []}]


@pytest.mark.parametrize("value", [0, -1, 1.5])
def test_invalid_max_clients_rejected(value):
    with pytest.raises(ValueError):
        RateLimiter(per_minute=1, max_clients=value)


def test_health_and_root_stay_public():
    client = TestClient(api_main.app)
    assert client.get("/health").status_code == 200
    assert client.get("/").json()["authentication"] == "per_tenant_bearer_token"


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


def test_roots_report_the_configured_rate_limit(monkeypatch):
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=7))
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=13))
    assert main.root()["capabilities"]["rate_limit_per_minute"] == 7
    assert TestClient(api_main.app).get("/").json()["rate_limit_per_minute"] == 13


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


def test_scheme_casing_and_whitespace_do_not_mint_fresh_buckets(monkeypatch):
    """A valid token keeps one bucket however the scheme is cased or padded."""
    monkeypatch.setattr(api_main, "rate_limiter", RateLimiter(per_minute=2))
    client = TestClient(api_main.app)
    variants = [f"Bearer {TOKEN}", f"bearer {TOKEN}", f"BEARER  {TOKEN} "]
    codes = [
        client.post("/run", json={"goal": "A is a B."},
                    headers={"Authorization": v}).status_code
        for v in variants
    ]
    assert codes == [200, 200, 429]

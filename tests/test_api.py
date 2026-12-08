"""Executable API contract tests: no network/model/secret prerequisites."""

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
from api.main import app

TOKEN = "0123456789abcdef0123456789abcdef"
client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


@pytest.fixture(autouse=True)
def _configured_token(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", TOKEN)
    monkeypatch.delenv("RHNS_API_AUTH_DISABLED", raising=False)
    api_main.rate_limiter.reset()


def test_health_is_diagnostic_not_production_claim():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["mode"] == "analysis_only"


def test_run_uses_local_bounded_search():
    r = client.post("/run", json={"goal": "fire causes smoke"})
    assert r.status_code == 200
    body = r.json()
    assert body["execution_mode"] == "analysis_only"
    assert body["verifier_status"] == "consistency_checked"
    assert body["subgoal_stack"] == ["causes(fire, smoke)"]
    assert body["best_state"] == "causes(fire, smoke)"
    assert body["rejected"] == []
    assert body["reward"] == 0.0
    assert body["tree_size"] == 2


def test_run_with_no_known_pattern_is_unverified():
    r = client.post("/run", json={"goal": "inspect current sales"})
    assert r.status_code == 200
    assert r.json()["verifier_status"] == "no_predicates"
    assert r.json()["tree_size"] == 1
    assert r.json()["best_state"] == ""


def test_run_rejects_conflicting_branches_and_keeps_consistent_ones():
    goal = "rex is a cat and rex is a dog and cat contradicts dog and rain causes floods"
    body = client.post("/run", json={"goal": goal}).json()
    rejected = {item["state"] for item in body["rejected"]}
    assert rejected == {"is_a(rex, cat)", "is_a(rex, dog)"}
    assert body["verifier_status"] == "consistency_checked"
    assert body["best_state"] not in rejected
    assert not rejected & set(body["subgoal_stack"])


def test_run_fails_closed_when_every_branch_is_rejected():
    body = client.post("/run", json={"goal": "a causes b and b causes a"}).json()
    assert body["verifier_status"] == "rejected_by_verifier"
    assert body["best_state"] == ""
    assert body["subgoal_stack"] == []
    assert len(body["rejected"]) == 2


def test_no_unsupported_schema():
    r = client.post("/run", json={"goal": "fire causes smoke", "schema": "autonomous_execution"})
    assert r.status_code == 422


def test_empty_and_long_goals_rejected():
    assert client.post("/run", json={"goal": ""}).status_code == 422
    assert client.post("/run", json={"goal": "a" * 2001}).status_code == 422


def test_batch_hard_limit():
    assert client.post("/run/batch", json=[]).status_code == 422
    assert client.post("/run/batch", json=["a"] * 21).status_code == 422
    result = client.post("/run/batch", json=["fire causes smoke", "cat is a animal"])
    assert result.status_code == 200
    assert result.json()["count"] == 2


def test_legacy_reason_does_not_pretend_to_execute():
    result = client.post("/reason", params={"goal": "fire causes smoke", "context": "notes"})
    assert result.status_code == 200
    assert result.json()["context_used"] is False
    assert result.json()["status"] == "completed"


def test_cors_is_not_wildcard_by_default():
    result = client.options(
        "/run",
        headers={"Origin": "https://untrusted.example", "Access-Control-Request-Method": "POST"},
    )
    assert result.headers.get("access-control-allow-origin") != "*"

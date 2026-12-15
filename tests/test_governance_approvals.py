"""Governance approvals: authenticated reviewers, signed and single-use decisions."""
import json
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rhns_adapter.ledger import GovernanceLedger
from rhns_adapter.reviewer_auth import (
    ReviewerConfigError,
    load_reviewer_keys,
    sign_approval,
)
from rhns_adapter.schemas import GateDecision
from rhns_adapter.supernova_mount import mount_into_supernova_os

API_TOKEN = "api-token-0123456789abcdef0123456789ab"
ALICE, ALICE_KEY = "alice", "alice-secret-0123456789abcdef0123456"
BOB, BOB_KEY = "bob", "bob-secret-0123456789abcdef012345678"
API = {"Authorization": f"Bearer {API_TOKEN}"}
JUSTIFICATION = "Checked against policy limits."


def escalation(proposal_id="p1"):
    return {
        "provider": "anthropic",
        "trace_id": f"trace-{proposal_id}",
        "intent": "payout",
        "raw_payload": {
            "id": proposal_id,
            "model": "m",
            "content": [{"type": "tool_use", "name": "stripe_create_payout", "input": {}}],
        },
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", API_TOKEN)
    monkeypatch.setenv("RHNS_REVIEWER_KEYS", json.dumps({ALICE: ALICE_KEY, BOB: BOB_KEY}))
    app = FastAPI()
    mount_into_supernova_os(app, db_path=str(tmp_path / "gov.sqlite"))
    return TestClient(app)


def escalate(client, proposal_id="p1"):
    response = client.post("/v1/governance/evaluate", json=escalation(proposal_id), headers=API)
    assert response.json()["decision"] == "ESCALATE_HUMAN"
    return response.json()["entry_hash"]


def approve(client, proposal_id, entry_hash, *, reviewer=ALICE, key=ALICE_KEY,
            bearer=None, verdict="APPROVE", signature=None, body_reviewer=None):
    if signature is None:
        signature = sign_approval(key, proposal_id=proposal_id, target_entry_hash=entry_hash,
                                  reviewer_id=reviewer, verdict=verdict,
                                  justification=JUSTIFICATION)
    return client.post(
        f"/v1/governance/approve/{proposal_id}",
        headers={"Authorization": f"Bearer {bearer or key}"},
        json={"reviewer_id": body_reviewer or reviewer, "verdict": verdict,
              "justification": JUSTIFICATION, "signature_hex": signature},
    )


def test_every_governance_route_requires_credentials(client):
    assert client.post("/v1/governance/evaluate", json=escalation()).status_code == 401
    assert client.get("/v1/governance/ledger/verify").status_code == 401
    entry = escalate(client)
    response = client.post("/v1/governance/approve/p1",
                           json={"reviewer_id": ALICE, "verdict": "APPROVE",
                                 "justification": JUSTIFICATION})
    assert response.status_code == 401
    assert approve(client, "p1", entry).status_code == 200


def test_api_token_is_not_a_reviewer_credential(client):
    entry = escalate(client)
    assert approve(client, "p1", entry, bearer=API_TOKEN).status_code == 401


def test_approvals_disabled_without_reviewer_keys(client, monkeypatch):
    entry = escalate(client)
    monkeypatch.delenv("RHNS_REVIEWER_KEYS")
    assert approve(client, "p1", entry).status_code == 503


def test_reviewer_cannot_act_in_someone_elses_name(client):
    entry = escalate(client)
    # Bob authenticates but claims to be Alice in the body.
    response = approve(client, "p1", entry, reviewer=BOB, key=BOB_KEY, body_reviewer=ALICE)
    assert response.status_code == 403


def test_signature_is_required_and_verified(client):
    entry = escalate(client)
    assert approve(client, "p1", entry, signature="").status_code == 403
    assert approve(client, "p1", entry, signature="00" * 32).status_code == 403
    # Signed with another reviewer's key.
    forged = sign_approval(BOB_KEY, proposal_id="p1", target_entry_hash=entry,
                           reviewer_id=ALICE, verdict="APPROVE", justification=JUSTIFICATION)
    assert approve(client, "p1", entry, signature=forged).status_code == 403


def test_signature_cannot_be_replayed_on_another_proposal(client):
    entry_one = escalate(client, "p1")
    escalate(client, "p2")
    signed_for_p1 = sign_approval(ALICE_KEY, proposal_id="p1", target_entry_hash=entry_one,
                                  reviewer_id=ALICE, verdict="APPROVE",
                                  justification=JUSTIFICATION)
    assert approve(client, "p2", entry_one, signature=signed_for_p1).status_code == 403


def test_signature_cannot_flip_the_verdict(client):
    entry = escalate(client)
    signed_reject = sign_approval(ALICE_KEY, proposal_id="p1", target_entry_hash=entry,
                                  reviewer_id=ALICE, verdict="REJECT",
                                  justification=JUSTIFICATION)
    assert approve(client, "p1", entry, verdict="APPROVE",
                   signature=signed_reject).status_code == 403


def test_escalation_can_be_decided_only_once(client):
    entry = escalate(client)
    assert approve(client, "p1", entry).status_code == 200
    second = approve(client, "p1", entry, reviewer=BOB, key=BOB_KEY, verdict="REJECT")
    assert second.status_code == 409
    assert "already decided" in second.json()["detail"]


def test_reject_records_deny_and_chain_stays_valid(client):
    entry = escalate(client)
    response = approve(client, "p1", entry, verdict="REJECT")
    assert response.json()["decision"] == "DENY"
    verify = client.get("/v1/governance/ledger/verify", headers=API).json()
    assert verify["valid"] is True and verify["entries_verified"] == 2


def test_recorded_override_names_the_authenticated_reviewer(client, tmp_path):
    entry = escalate(client)
    approve(client, "p1", entry)
    ledger = GovernanceLedger(str(tmp_path / "gov.sqlite"))
    with ledger._connect() as conn:
        payload = json.loads(conn.execute(
            "SELECT canonical_payload_json FROM governance_ledger "
            "WHERE record_type='APPROVAL_OVERRIDE'").fetchone()[0])
    assert payload["reviewer_id"] == ALICE
    assert payload["reviewer_authenticated"] is True
    assert payload["target_entry_hash"] == entry


def test_concurrent_decisions_record_exactly_one(tmp_path):
    ledger = GovernanceLedger(str(tmp_path / "gov.sqlite"))
    ledger.append({"id": "p9", "trace_id": "t", "provider": "other", "model": "m"},
                  GateDecision.ESCALATE_HUMAN, [])
    outcomes = []
    barrier = threading.Barrier(8)

    def decide(i):
        barrier.wait()
        try:
            ledger.record_approval_override(
                proposal_id="p9", reviewer_id=f"r{i}", verdict="APPROVE",
                justification="concurrent", signature_hex="")
            outcomes.append("ok")
        except ValueError:
            outcomes.append("conflict")
        except Exception as exc:  # sqlite "database is locked" would also be a refusal
            outcomes.append(type(exc).__name__)

    threads = [threading.Thread(target=decide, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 1
    assert ledger.verify_chain()["entries_verified"] == 2


def test_stale_entry_hash_is_refused(tmp_path):
    ledger = GovernanceLedger(str(tmp_path / "gov.sqlite"))
    ledger.append({"id": "p5", "trace_id": "t", "provider": "other", "model": "m"},
                  GateDecision.ESCALATE_HUMAN, [])
    with pytest.raises(ValueError, match="changed since"):
        ledger.record_approval_override(
            proposal_id="p5", reviewer_id="r", verdict="APPROVE", justification="x" * 5,
            signature_hex="", expected_target_entry_hash="f" * 64)


@pytest.mark.parametrize("raw", [
    "nope", "{}", json.dumps({"a": "short"}), json.dumps({"!bad": "k" * 40}),
    json.dumps({"alice": "k" * 40, "bob": "k" * 40}),
])
def test_invalid_reviewer_configuration(monkeypatch, raw):
    monkeypatch.setenv("RHNS_REVIEWER_KEYS", raw)
    with pytest.raises(ReviewerConfigError):
        load_reviewer_keys()

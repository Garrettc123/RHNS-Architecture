"""Signed audit checkpoints detect truncation and rewrites the hash chain alone misses."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import main
from audit.checkpoint import (
    AnchorLog,
    CheckpointError,
    make_checkpoint,
    verify_against_checkpoint,
)
from audit.ledger import AuditLedger, SQLiteAuditLedger
from security import RateLimiter

KEY = b"checkpoint-key-0123456789abcdef0123"
TOKEN = "0123456789abcdef0123456789abcdef"
PLAN = {"goal": "g", "actions": [{"action_id": "a1", "operation": "read", "target": "x"}]}


def filled(ledger, n):
    for i in range(n):
        ledger.record("test", "event", {"i": i})
    return ledger


def test_truncation_is_invisible_to_the_chain_but_caught_by_checkpoint(tmp_path):
    path = str(tmp_path / "audit.db")
    ledger = filled(SQLiteAuditLedger(path), 5)
    checkpoint = make_checkpoint(ledger, KEY)
    ledger.close()

    # Drop the last two rows behind the ledger's back (bypassing its triggers).
    with sqlite3.connect(path) as conn:
        triggers = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")]
        for name in triggers:
            conn.execute(f"DROP TRIGGER {name}")
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE '%prev_hash%'"
        ).fetchone()[0]
        conn.execute(f"DELETE FROM {table} WHERE entry_index >= 3")

    reopened = SQLiteAuditLedger(path)
    assert reopened.verify_chain() is True  # the chain alone cannot see it
    with pytest.raises(CheckpointError, match="truncated"):
        verify_against_checkpoint(reopened, checkpoint, KEY)


def test_full_rewrite_is_caught():
    original = filled(AuditLedger(), 3)
    checkpoint = make_checkpoint(original, KEY)
    forged = AuditLedger()
    forged.record("test", "event", {"i": "forged"})
    filled(forged, 2)
    assert forged.verify_chain() is True
    with pytest.raises(CheckpointError, match="rewritten"):
        verify_against_checkpoint(forged, checkpoint, KEY)


def test_growth_after_checkpoint_is_fine():
    ledger = filled(AuditLedger(), 2)
    checkpoint = make_checkpoint(ledger, KEY)
    filled(ledger, 3)
    result = verify_against_checkpoint(ledger, checkpoint, KEY)
    assert result["entries_since_checkpoint"] == 3


def test_tampered_or_wrongly_keyed_checkpoint_rejected():
    ledger = filled(AuditLedger(), 2)
    checkpoint = make_checkpoint(ledger, KEY)
    with pytest.raises(CheckpointError, match="signature"):
        verify_against_checkpoint(ledger, {**checkpoint, "entry_count": 1}, KEY)
    with pytest.raises(CheckpointError, match="signature"):
        verify_against_checkpoint(ledger, checkpoint, b"x" * 40)
    with pytest.raises(CheckpointError):
        make_checkpoint(ledger, b"short")


def test_empty_ledger_checkpoint():
    ledger = AuditLedger()
    checkpoint = make_checkpoint(ledger, KEY)
    assert checkpoint["entry_count"] == 0
    filled(ledger, 1)
    assert verify_against_checkpoint(ledger, checkpoint, KEY)["consistent"]


def test_anchor_log_links_and_detects_edits(tmp_path):
    ledger = filled(AuditLedger(), 1)
    log = AnchorLog(str(tmp_path / "anchors.jsonl"))
    clock = iter(range(1000, 2000)).__next__
    for _ in range(3):
        log.append_checkpoint(ledger, KEY, clock=clock)
        filled(ledger, 1)
    assert log.verify(KEY)["checkpoints"] == 3

    lines = log.path.read_text().splitlines()
    # Deleting a middle checkpoint breaks the link.
    log.path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    with pytest.raises(CheckpointError, match="link"):
        log.verify(KEY)
    # Editing a checkpoint breaks its signature.
    edited = json.loads(lines[1])
    edited["entry_count"] += 1
    log.path.write_text("\n".join([lines[0], json.dumps(edited), lines[2]]) + "\n")
    with pytest.raises(CheckpointError, match="signature"):
        log.verify(KEY)


def test_anchor_log_refuses_to_extend_over_a_truncated_ledger(tmp_path):
    ledger = filled(AuditLedger(), 3)
    log = AnchorLog(str(tmp_path / "anchors.jsonl"))
    log.append_checkpoint(ledger, KEY)
    ledger.entries.pop()
    with pytest.raises(CheckpointError, match="truncated"):
        log.append_checkpoint(ledger, KEY)


def test_refuses_to_checkpoint_a_broken_chain():
    ledger = filled(AuditLedger(), 2)
    ledger.entries[0].payload = {"i": "edited"}
    with pytest.raises(CheckpointError, match="does not verify"):
        make_checkpoint(ledger, KEY)


# ── main.py wiring ──────────────────────────────────────────────────────────

@pytest.fixture
def app_with_anchor(tmp_path, monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", TOKEN)
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("RHNS_AUDIT_CHECKPOINT_KEY", KEY.decode())
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(main, "rate_limiter", RateLimiter(per_minute=60))
    monkeypatch.setattr(main, "anchor_log", AnchorLog(str(tmp_path / "anchors.jsonl")))
    return TestClient(main.app, headers={"Authorization": f"Bearer {TOKEN}"})


def test_checkpoint_endpoint_and_truncation_blocks_decisions(app_with_anchor):
    client = app_with_anchor
    assert client.post("/reason", json=PLAN).status_code == 200
    assert client.post("/reason", json=PLAN).status_code == 200
    response = client.post("/audit/checkpoint")
    assert response.status_code == 200
    assert response.json()["checkpoint"]["entry_count"] == 2
    assert client.get("/health").json()["audit_anchor"] == "consistent"

    main.ledger.entries.pop()  # truncate behind the API's back
    assert main.ledger.verify_chain() is True
    assert client.get("/health").status_code == 503
    assert client.post("/reason", json=PLAN).status_code == 503
    assert client.post("/audit/checkpoint").status_code == 409


def test_checkpoint_endpoint_requires_auth_and_configuration(app_with_anchor, monkeypatch):
    assert TestClient(main.app).post("/audit/checkpoint").status_code == 401
    monkeypatch.delenv("RHNS_AUDIT_CHECKPOINT_KEY")
    assert app_with_anchor.post("/audit/checkpoint").status_code == 503
    monkeypatch.setattr(main, "anchor_log", None)
    assert app_with_anchor.get("/health").json()["audit_anchor"] == "unconfigured"

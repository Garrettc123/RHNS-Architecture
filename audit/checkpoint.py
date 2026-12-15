"""Signed checkpoints of an audit chain, and an append-only anchor log.

A hash chain alone detects edits to entries it still contains, but not an
attacker who truncates the tail or rewrites the whole chain consistently.
A checkpoint records ``(entry_count, head_index, head_hash)`` at a moment in
time, signed with HMAC-SHA256 under ``RHNS_AUDIT_CHECKPOINT_KEY``. Verifying
the ledger against a checkpoint taken earlier proves the ledger still
contains that exact prefix: truncation, deletion or rewrite of any entry up
to the checkpoint is detected.

Checkpoints are appended to a JSON-lines anchor log; each line includes the
hash of the previous line, so removing or editing a checkpoint in the
middle of the log is detected as well.

What this does not do on its own: if the anchor log sits on the same host
and the attacker also controls the checkpoint key, they can rewrite both.
Real external anchoring means copying each checkpoint somewhere the ledger
operator cannot rewrite (WORM/object-lock storage, a transparency log, a
separate party). ``verify_against_checkpoint`` accepts a checkpoint from any
such place, so the external copy is what gives the guarantee.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

CHECKPOINT_VERSION = "rhns-audit-checkpoint-v1"
MIN_CHECKPOINT_KEY_BYTES = 32
GENESIS_HASH = "0" * 64
_SIGNED_FIELDS = (
    "version", "ledger_id", "entry_count", "head_index", "head_hash",
    "created_at", "prev_checkpoint_hash",
)


class CheckpointError(ValueError):
    """A checkpoint or anchor log failed verification."""


def checkpoint_key_from_env(variable: str = "RHNS_AUDIT_CHECKPOINT_KEY") -> Optional[bytes]:
    raw = os.getenv(variable, "")
    key = raw.encode("utf-8")
    return key if len(key) >= MIN_CHECKPOINT_KEY_BYTES else None


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sign(key: bytes, body: Dict[str, Any]) -> str:
    return hmac.new(key, _canonical({k: body[k] for k in _SIGNED_FIELDS}), hashlib.sha256).hexdigest()


def checkpoint_hash(checkpoint: Dict[str, Any]) -> str:
    """Digest of a whole checkpoint line, used to link the anchor log."""
    return hashlib.sha256(_canonical(checkpoint)).hexdigest()


def _entries(ledger) -> list:
    entries = ledger.entries
    return list(entries() if callable(entries) else entries)


def make_checkpoint(ledger, key: bytes, *, ledger_id: str = "rhns-audit",
                    prev_checkpoint_hash: str = GENESIS_HASH,
                    clock=time.time) -> Dict[str, Any]:
    """Sign the ledger's current head. Refuses to checkpoint a broken chain."""
    if len(key) < MIN_CHECKPOINT_KEY_BYTES:
        raise CheckpointError(f"checkpoint key must be at least {MIN_CHECKPOINT_KEY_BYTES} bytes")
    if not ledger.verify_chain():
        raise CheckpointError("refusing to checkpoint a ledger whose chain does not verify")
    entries = _entries(ledger)
    head = entries[-1] if entries else None
    body: Dict[str, Any] = {
        "version": CHECKPOINT_VERSION,
        "ledger_id": ledger_id,
        "entry_count": len(entries),
        "head_index": head.index if head else -1,
        "head_hash": head.hash if head else GENESIS_HASH,
        "created_at": float(clock()),
        "prev_checkpoint_hash": prev_checkpoint_hash,
    }
    body["signature"] = _sign(key, body)
    return body


def verify_checkpoint_signature(checkpoint: Dict[str, Any], key: bytes) -> None:
    try:
        if checkpoint.get("version") != CHECKPOINT_VERSION:
            raise CheckpointError("unknown checkpoint version")
        expected = _sign(key, checkpoint)
    except KeyError as exc:
        raise CheckpointError(f"checkpoint is missing field {exc.args[0]!r}") from None
    if not hmac.compare_digest(expected, str(checkpoint.get("signature", ""))):
        raise CheckpointError("checkpoint signature is invalid")


def verify_against_checkpoint(ledger, checkpoint: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    """Prove the ledger still contains the exact prefix the checkpoint signed.

    Raises CheckpointError on a bad signature, a broken chain, truncation
    (fewer entries than checkpointed) or a rewritten prefix (the entry at the
    checkpointed position has a different hash).
    """
    verify_checkpoint_signature(checkpoint, key)
    if not ledger.verify_chain():
        raise CheckpointError("ledger chain does not verify")
    entries = _entries(ledger)
    count = int(checkpoint["entry_count"])
    if len(entries) < count:
        raise CheckpointError(
            f"ledger truncated: {len(entries)} entries, checkpoint recorded {count}"
        )
    if count:
        entry = entries[count - 1]
        if entry.index != checkpoint["head_index"] or entry.hash != checkpoint["head_hash"]:
            raise CheckpointError(
                f"ledger rewritten: entry {count - 1} no longer matches the checkpoint"
            )
    return {
        "consistent": True,
        "checkpoint_entry_count": count,
        "ledger_entry_count": len(entries),
        "entries_since_checkpoint": len(entries) - count,
    }


class AnchorLog:
    """Append-only JSON-lines file of linked, signed checkpoints."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._lock = threading.Lock()

    def read(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        try:
            return [json.loads(line) for line in lines if line.strip()]
        except json.JSONDecodeError:
            raise CheckpointError("anchor log is not valid JSON lines") from None

    def latest(self) -> Optional[Dict[str, Any]]:
        records = self.read()
        return records[-1] if records else None

    def verify(self, key: bytes) -> Dict[str, Any]:
        """Check every signature, the line links, and that counts never decrease."""
        prev_hash = GENESIS_HASH
        prev_count = 0
        records = self.read()
        for position, checkpoint in enumerate(records):
            verify_checkpoint_signature(checkpoint, key)
            if checkpoint["prev_checkpoint_hash"] != prev_hash:
                raise CheckpointError(f"anchor log link broken at line {position + 1}")
            if checkpoint["entry_count"] < prev_count:
                raise CheckpointError(f"anchor log goes backwards at line {position + 1}")
            prev_hash = checkpoint_hash(checkpoint)
            prev_count = checkpoint["entry_count"]
        return {"valid": True, "checkpoints": len(records), "tip": prev_hash}

    def append_checkpoint(self, ledger, key: bytes, *, ledger_id: str = "rhns-audit",
                          clock=time.time) -> Dict[str, Any]:
        """Verify the log and the ledger against its last checkpoint, then extend it."""
        with self._lock:
            self.verify(key)
            last = self.latest()
            if last is not None:
                verify_against_checkpoint(ledger, last, key)
            checkpoint = make_checkpoint(
                ledger, key, ledger_id=ledger_id,
                prev_checkpoint_hash=checkpoint_hash(last) if last else GENESIS_HASH,
                clock=clock,
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(checkpoint, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return checkpoint

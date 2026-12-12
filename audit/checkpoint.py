"""Signed audit checkpoints and per-entry receipts.

A checkpoint is a signed statement "after ``size`` entries, the ledger's RFC
9162 Merkle root is ``root`` and its hash-chain tip is ``tip``". Exported and
stored somewhere the operator does not control alone (a Git repository, an
auditor's inbox, a WORM bucket), checkpoints turn the ledger into a
tamper-evident log: a later rewrite or truncation of the first ``size``
entries no longer reproduces the signed root.

A receipt proves one entry is in the checkpointed ledger with an inclusion
proof, without disclosing any other entry. Both verify offline with the public
keys from ``GET /.well-known/jwks.json``.

This module signs and verifies. It does not schedule exports or anchor
anything externally by itself.
"""
from __future__ import annotations

import os
import re
from typing import Any, Sequence

from audit.ledger import AuditLedger, _entry_digest
from audit.merkle import (
    consistency_proof,
    inclusion_proof,
    leaf_hash,
    merkle_root,
    verify_consistency,
    verify_inclusion,
)
from security.signing import TYP_AUDIT_CHECKPOINT, SignatureInvalid, verify_with_jwks

DEFAULT_LEDGER_ID = "rhns-governance-audit"
LEDGER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CLAIM_FIELDS = frozenset({"iss", "ledger", "size", "root", "tip", "iat"})


def ledger_id() -> str:
    value = os.getenv("RHNS_LEDGER_ID", "").strip() or DEFAULT_LEDGER_ID
    if not LEDGER_ID_PATTERN.fullmatch(value):
        raise ValueError("RHNS_LEDGER_ID must be 1-128 letters, digits, '_', '.', ':' or '-'")
    return value


def _leaves(entries: Sequence[Any]) -> list[bytes]:
    return [leaf_hash(entry.hash) for entry in entries]


def checkpoint_claims(entries: Sequence[Any], *, issuer: str, ledger: str, now: float) -> dict[str, Any]:
    return {
        "iss": issuer,
        "ledger": ledger,
        "size": len(entries),
        "root": merkle_root(_leaves(entries)).hex(),
        "tip": entries[-1].hash if entries else AuditLedger.GENESIS_HASH,
        "iat": int(now),
    }


def validate_claims(claims: Any) -> dict[str, Any]:
    if not isinstance(claims, dict) or set(claims) != _CLAIM_FIELDS:
        raise SignatureInvalid("malformed_checkpoint", "checkpoint claims have unexpected fields")
    if type(claims["size"]) is not int or claims["size"] < 0:
        raise SignatureInvalid("malformed_checkpoint", "size must be a non-negative integer")
    if type(claims["iat"]) is not int:
        raise SignatureInvalid("malformed_checkpoint", "iat must be an integer")
    for field in ("root", "tip"):
        if not isinstance(claims[field], str) or not _HEX64.fullmatch(claims[field]):
            raise SignatureInvalid("malformed_checkpoint", f"{field} must be 64 lowercase hex")
    if not isinstance(claims["iss"], str) or not isinstance(claims["ledger"], str):
        raise SignatureInvalid("malformed_checkpoint", "iss and ledger must be strings")
    return claims


def compare_with_ledger(claims: dict[str, Any], entries: Sequence[Any]) -> dict[str, Any]:
    """Is the live ledger an append-only extension of a checkpoint?"""
    size = claims["size"]
    result = {"checkpoint_size": size, "current_size": len(entries)}
    if size > len(entries):
        return {**result, "consistent": False, "reason": "ledger_truncated"}
    prefix = entries[:size]
    root = merkle_root(_leaves(prefix)).hex()
    tip = prefix[-1].hash if prefix else AuditLedger.GENESIS_HASH
    if root != claims["root"] or tip != claims["tip"]:
        return {**result, "consistent": False, "reason": "history_rewritten"}
    return {**result, "consistent": True, "reason": None}


def entry_record(entry: Any) -> dict[str, Any]:
    return {
        "index": entry.index,
        "timestamp": entry.timestamp,
        "module": entry.module,
        "event": entry.event,
        "payload": entry.payload,
        "prev_hash": entry.prev_hash,
        "hash": entry.hash,
    }


def build_receipt(entries: Sequence[Any], index: int, checkpoint_token: str) -> dict[str, Any]:
    leaves = _leaves(entries)
    return {
        "version": 1,
        "entry": entry_record(entries[index]),
        "inclusion": {
            "leaf_index": index,
            "tree_size": len(entries),
            "proof": [item.hex() for item in inclusion_proof(index, leaves)],
        },
        "checkpoint": checkpoint_token,
    }


def build_consistency(entries: Sequence[Any], old_size: int) -> list[str]:
    return [item.hex() for item in consistency_proof(old_size, _leaves(entries))]


def verify_checkpoint_offline(token: str, jwks: dict[str, Any]) -> dict[str, Any]:
    return validate_claims(verify_with_jwks(token, TYP_AUDIT_CHECKPOINT, jwks))


def verify_receipt_offline(receipt: dict[str, Any], jwks: dict[str, Any]) -> dict[str, Any]:
    """Verify a receipt with nothing but the published keys. Raises SignatureInvalid."""
    if not isinstance(receipt, dict) or receipt.get("version") != 1:
        raise SignatureInvalid("malformed_receipt", "unsupported receipt version")
    claims = verify_checkpoint_offline(receipt.get("checkpoint"), jwks)
    entry, inclusion = receipt.get("entry"), receipt.get("inclusion")
    if not isinstance(entry, dict) or not isinstance(inclusion, dict):
        raise SignatureInvalid("malformed_receipt", "entry and inclusion are required")
    try:
        recomputed = _entry_digest(entry["index"], entry["timestamp"], entry["module"],
                                   entry["event"], entry["payload"], entry["prev_hash"])
        proof = [bytes.fromhex(item) for item in inclusion["proof"]]
        index, size = inclusion["leaf_index"], inclusion["tree_size"]
    except (KeyError, TypeError, ValueError):
        raise SignatureInvalid("malformed_receipt", "receipt fields are incomplete") from None
    if recomputed != entry.get("hash"):
        raise SignatureInvalid("entry_hash_mismatch", "entry content does not match its hash")
    if index != entry["index"] or size != claims["size"]:
        raise SignatureInvalid("proof_mismatch", "proof does not refer to the signed checkpoint")
    if not verify_inclusion(leaf_hash(entry["hash"]), index, size, proof, bytes.fromhex(claims["root"])):
        raise SignatureInvalid("proof_invalid", "inclusion proof does not reach the signed root")
    return {"valid": True, "ledger": claims["ledger"], "issuer": claims["iss"],
            "tree_size": size, "index": index, "event": entry["event"]}


def verify_consistency_offline(old_token: str, new_token: str, proof_hex: Sequence[str],
                               jwks: dict[str, Any]) -> dict[str, Any]:
    """Check that a newer signed checkpoint extends an older one, without the ledger."""
    old = verify_checkpoint_offline(old_token, jwks)
    new = verify_checkpoint_offline(new_token, jwks)
    if old["ledger"] != new["ledger"] or old["iss"] != new["iss"]:
        raise SignatureInvalid("ledger_mismatch", "checkpoints belong to different ledgers")
    try:
        proof = [bytes.fromhex(item) for item in proof_hex]
    except (TypeError, ValueError):
        raise SignatureInvalid("malformed_proof", "proof must be a list of hex hashes") from None
    consistent = verify_consistency(old["size"], new["size"], bytes.fromhex(old["root"]),
                                    bytes.fromhex(new["root"]), proof)
    return {"consistent": consistent, "old_size": old["size"], "new_size": new["size"],
            "ledger": new["ledger"]}

"""Fail-closed audit writes shared by the control-plane endpoints.

Every state change is written to the hash-chained ledger *before* it is
applied, and the chain is verified before and after the append. If the ledger
is invalid or unavailable, the caller must not change state or answer.
"""
from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from audit.ledger import AuditLedger, _entry_digest

GOVERNANCE_MODULE = "governance.approvals"


class AuditUnavailable(RuntimeError):
    """The audit chain is invalid or its storage failed; deny the request."""


def guarded_record(ledger: Any, module: str, event: str, payload: dict[str, Any]):
    try:
        if not ledger.verify_chain():
            raise AuditUnavailable("audit chain failed verification")
        entry = ledger.record(module, event, payload)
        if not ledger.verify_chain():
            raise AuditUnavailable("audit chain failed verification after append")
    except AuditUnavailable:
        raise
    except Exception as exc:
        raise AuditUnavailable("audit storage unavailable") from exc
    return entry


def best_effort_record(ledger: Any, module: str, event: str, payload: dict[str, Any]) -> None:
    """Record a compensating note; never raises (the primary error is already being returned)."""
    try:
        guarded_record(ledger, module, event, payload)
    except AuditUnavailable:
        pass


def find_entry(entries: Sequence[Any], module: str, event: str,
               predicate: Callable[[dict[str, Any]], bool]) -> Optional[Any]:
    for entry in entries:
        if entry.module == module and entry.event == event and isinstance(entry.payload, dict):
            if predicate(entry.payload):
                return entry
    return None


def verify_entry_list(entries: Sequence[Any]) -> bool:
    """Verify an already-loaded list of entries, so checks and use share one snapshot."""
    previous = AuditLedger.GENESIS_HASH
    for index, entry in enumerate(entries):
        if entry.index != index or entry.prev_hash != previous:
            return False
        if _entry_digest(entry.index, entry.timestamp, entry.module, entry.event,
                         entry.payload, entry.prev_hash) != entry.hash:
            return False
        previous = entry.hash
    return True


def verified_entries(ledger: Any) -> list:
    """Load the ledger once and verify that snapshot. Raises AuditUnavailable."""
    try:
        entries = list(ledger.entries)
    except Exception as exc:
        raise AuditUnavailable("audit storage unavailable") from exc
    if not verify_entry_list(entries):
        raise AuditUnavailable("audit chain failed verification")
    return entries

"""Reviewer credentials and signed approvals for the governance router.

Reviewers are configured with ``RHNS_REVIEWER_KEYS`` (a JSON object
``{"<reviewer_id>": "<secret>"}``) or ``RHNS_REVIEWER_KEYS_FILE`` (a path to
the same JSON). Each secret is at least 32 UTF-8 bytes and unique.

An approval needs both:

1. ``Authorization: Bearer <secret>``: identifies the reviewer. The body's
   ``reviewer_id`` must name that same reviewer, so a caller cannot record a
   decision under someone else's name.
2. ``signature_hex``: HMAC-SHA256 with the reviewer's secret over
   :func:`approval_message`, which binds the verdict and justification to the
   exact ledger entry being decided. A signature for one proposal or entry
   cannot be replayed against another.

These are shared-secret HMACs: the server holds the same key, so they prove
the request came from someone holding the reviewer's secret, not
non-repudiation against the operator. Asymmetric signatures (e.g. Ed25519
with keys only the reviewer holds) would be needed for that.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from typing import Dict, Optional, Tuple

from fastapi import HTTPException, Request

MIN_REVIEWER_SECRET_BYTES = 32
APPROVAL_SIGNATURE_VERSION = "rhns-approval-v1"
_REVIEWER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{1,127}$")


class ReviewerConfigError(ValueError):
    """Reviewer keys are misconfigured; approvals stay disabled."""


def load_reviewer_keys() -> Dict[str, str]:
    """Validated ``{reviewer_id: secret}``. Raises ReviewerConfigError."""
    path = os.getenv("RHNS_REVIEWER_KEYS_FILE", "").strip()
    raw = os.getenv("RHNS_REVIEWER_KEYS", "").strip()
    if path and raw:
        raise ReviewerConfigError("set only one of RHNS_REVIEWER_KEYS and RHNS_REVIEWER_KEYS_FILE")
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read().strip()
        except OSError as exc:
            raise ReviewerConfigError(f"cannot read RHNS_REVIEWER_KEYS_FILE: {exc.strerror}") from None
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise ReviewerConfigError("reviewer key map is not valid JSON") from None
    if not isinstance(parsed, dict) or not parsed:
        raise ReviewerConfigError("reviewer key map must be a non-empty JSON object")
    seen = set()
    for reviewer_id, secret in parsed.items():
        if not _REVIEWER_ID_PATTERN.match(reviewer_id):
            raise ReviewerConfigError("reviewer key map has a malformed reviewer id")
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < MIN_REVIEWER_SECRET_BYTES:
            raise ReviewerConfigError(
                f"secret for reviewer {reviewer_id!r} must be a string of at least "
                f"{MIN_REVIEWER_SECRET_BYTES} UTF-8 bytes"
            )
        if secret in seen:
            raise ReviewerConfigError("the same secret is configured for more than one reviewer")
        seen.add(secret)
    return dict(parsed)


def _bearer(request: Request) -> Optional[str]:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def authenticate_reviewer(request: Request) -> Tuple[str, str]:
    """Return ``(reviewer_id, secret)`` or raise 503 (unconfigured) / 401."""
    try:
        keys = load_reviewer_keys()
    except ReviewerConfigError as exc:
        raise HTTPException(503, f"Approvals are disabled: {exc}.") from None
    if not keys:
        raise HTTPException(
            503, "Approvals are disabled: configure RHNS_REVIEWER_KEYS or RHNS_REVIEWER_KEYS_FILE."
        )
    supplied = _bearer(request)
    matched: Optional[Tuple[str, str]] = None
    if supplied is not None:
        supplied_digest = hashlib.sha256(supplied.encode("utf-8")).digest()
        for reviewer_id, secret in keys.items():
            if hmac.compare_digest(
                supplied_digest, hashlib.sha256(secret.encode("utf-8")).digest()
            ):
                matched = (reviewer_id, secret)
    if matched is None:
        raise HTTPException(401, "Invalid or missing reviewer credential.",
                            headers={"WWW-Authenticate": "Bearer"})
    return matched


def approval_message(*, proposal_id: str, target_entry_hash: str, reviewer_id: str,
                     verdict: str, justification: str) -> bytes:
    """The exact bytes a reviewer signs."""
    body = {
        "version": APPROVAL_SIGNATURE_VERSION,
        "proposal_id": proposal_id,
        "target_entry_hash": target_entry_hash,
        "reviewer_id": reviewer_id,
        "verdict": verdict,
        "justification": justification,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_approval(secret: str, **fields: str) -> str:
    """Client-side helper: hex HMAC-SHA256 of :func:`approval_message`."""
    return hmac.new(secret.encode("utf-8"), approval_message(**fields), hashlib.sha256).hexdigest()


def signature_is_valid(secret: str, signature_hex: str, **fields: str) -> bool:
    expected = sign_approval(secret, **fields)
    return hmac.compare_digest(expected.encode("ascii"),
                               signature_hex.strip().lower().encode("ascii", "replace"))

"""Approval workflow: request -> human decision -> signed grant -> single-use redemption.

Invariants (each is enforced in code and covered by tests):

1. Audit first, then state. Every transition is written to the verified
   hash-chained ledger before the approval store changes. If the audit write
   fails, nothing changes.
2. A grant is honoured only if it verifies (EdDSA, issuer, audience, tenant,
   expiry), its plan digest matches the plan presented, the stored grant is
   active, and its issuance (grant id and token hash) is in the verified ledger.
3. Separation of duties: the credential that requested an approval cannot
   decide it. The approver attests to the exact plan digest they reviewed.
4. Grants are single-use, short-lived and revocable. Redemption never executes
   anything; it tells an executor that this exact plan is authorized once.
5. Tenant isolation: every lookup is scoped by the caller's credential tenant.
   Another tenant's records answer 404, never 403.

If the store write loses a race or fails after the audit entry is written, a
compensating audit note records that the transition did not take effect. Such
an entry never yields a usable grant, by invariant 2.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from audit.checkpoint import (
    build_consistency,
    build_receipt,
    checkpoint_claims,
    compare_with_ledger,
    ledger_id,
    validate_claims,
)
from audit.guard import (
    GOVERNANCE_MODULE,
    AuditUnavailable,
    best_effort_record,
    find_entry,
    guarded_record,
    verified_entries,
)
from governance.approvals import (
    GRANT_ACTIVE,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    ApprovalStoreError,
)
from governance.policy import assess_for_approval, plan_digest
from security.credentials import Principal
from security.signing import (
    MAX_TOKEN_BYTES,
    TYP_APPROVAL_GRANT,
    TYP_AUDIT_CHECKPOINT,
    Keyring,
    SignatureInvalid,
    SigningUnavailable,
)

AUDIENCE = "rhns-executor"
DEFAULT_ISSUER = "rhns-governance"
REQUEST_TTL_DEFAULT, REQUEST_TTL_MIN, REQUEST_TTL_MAX = 86_400, 300, 7 * 86_400
GRANT_TTL_DEFAULT, GRANT_TTL_MIN, GRANT_TTL_MAX = 900, 60, 86_400
REQUEST_ID_PATTERN = re.compile(r"^apr_[0-9a-f]{32}$")
# Bounded size: the plan digest binds every action, so the grant never lists
# them (non-ASCII action ids would otherwise push a grant past MAX_TOKEN_BYTES).
_GRANT_CLAIMS = frozenset({"iss", "aud", "jti", "sub", "tenant_id", "plan_digest", "action_count",
                           "approver", "requester", "iat", "exp"})
_ISSUER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class GovernanceError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 extra: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def iso(timestamp: Optional[float]) -> Optional[str]:
    """ISO 8601 UTC, or the raw epoch seconds if a stored value is out of range."""
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return f"{timestamp:.0f}"


def issuer_from_env() -> str:
    issuer = os.getenv("RHNS_ISSUER", "").strip() or DEFAULT_ISSUER
    if not _ISSUER_PATTERN.fullmatch(issuer):
        raise ValueError("RHNS_ISSUER must be 1-128 letters, digits, '_', '.', ':' or '-'")
    return issuer


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest_or_none(plan: Any) -> Optional[str]:
    try:
        return plan_digest(plan)
    except (TypeError, ValueError, RecursionError):
        return None


@dataclass
class ControlPlane:
    """Everything the workflow needs, as providers so tests can swap any part."""

    ledger: Callable[[], Any]
    store: Callable[[], Any]
    keyring: Callable[[], Keyring]
    persistence_required: Callable[[], bool]
    audit_storage_ready: Callable[[], bool]
    audit_storage_name: Callable[[], str]
    rate_limiter: Callable[[], Any]
    clock: Callable[[], float] = time.time
    issuer: Callable[[], str] = field(default=issuer_from_env)


class ApprovalService:
    def __init__(self, control_plane: ControlPlane):
        self.cp = control_plane

    # ── shared guards ──────────────────────────────────────────────────────
    def _store(self):
        try:
            store = self.cp.store()
        except ApprovalStoreError as exc:
            raise GovernanceError(503, "approval_store_unavailable", str(exc)) from None
        if self.cp.persistence_required():
            if not getattr(store, "durable", False):
                raise GovernanceError(
                    503, "approval_store_not_durable",
                    "Approvals require durable storage: set RHNS_APPROVALS_DATABASE_URL "
                    "or RHNS_APPROVALS_DB_PATH.")
            if not self.cp.audit_storage_ready():
                raise GovernanceError(503, "audit_not_durable",
                                      "Approvals require persistent audit storage.")
        return store

    def _keyring(self, *, sign: bool) -> Keyring:
        try:
            keyring = self.cp.keyring()
        except SigningUnavailable as exc:
            raise GovernanceError(503, "signing_unavailable", str(exc)) from None
        if sign and not keyring.can_sign:
            raise GovernanceError(503, "signing_unavailable",
                                  "No signing key is configured (RHNS_SIGNING_KEY).")
        return keyring

    def _audit(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = guarded_record(self.cp.ledger(), GOVERNANCE_MODULE, event, payload)
        except AuditUnavailable:
            raise GovernanceError(503, "audit_unavailable",
                                  "Audit integrity check failed or storage is unavailable; "
                                  "nothing was changed.") from None
        return {"index": entry.index, "hash": entry.hash, "storage": self.cp.audit_storage_name()}

    def _note(self, event: str, payload: dict[str, Any]) -> None:
        best_effort_record(self.cp.ledger(), GOVERNANCE_MODULE, event, payload)

    def _entries(self) -> list:
        try:
            return verified_entries(self.cp.ledger())
        except AuditUnavailable:
            raise GovernanceError(503, "audit_unavailable",
                                  "Audit integrity check failed or storage is unavailable.") from None

    def _issuer(self) -> str:
        try:
            return self.cp.issuer()
        except ValueError as exc:
            raise GovernanceError(503, "issuer_misconfigured", str(exc)) from None

    def _ledger_id(self) -> str:
        try:
            return ledger_id()
        except ValueError as exc:
            raise GovernanceError(503, "ledger_misconfigured", str(exc)) from None

    def _record(self, store, principal: Principal, request_id: str) -> dict[str, Any]:
        record = (store.get(principal.tenant_id, request_id)
                  if REQUEST_ID_PATTERN.fullmatch(request_id) else None)
        if record is None:
            raise GovernanceError(404, "approval_not_found", "No such approval request for this tenant.")
        return record

    def _store_call(self, note_event: str, note: dict[str, Any], call: Callable[[], Any]):
        try:
            return call()
        except ApprovalStoreError:
            self._note(note_event, note)
            raise GovernanceError(503, "approval_store_unavailable",
                                  "The audit entry was written but the change was not stored; "
                                  "a compensating audit note records this.") from None

    def view(self, record: dict[str, Any], *, include_plan: bool = True,
             viewer: Optional[Principal] = None) -> dict[str, Any]:
        """Public view of a record. The grant token is shown only to the key that
        requested the approval (it hands the token to its executor), only on a
        single-record read, and only while the grant is active."""
        now = self.cp.clock()
        status = record["status"]
        if status == STATUS_PENDING and record["expires_at"] <= now:
            status = "expired"
        grant = None
        if record["grant_id"]:
            grant_status = record["grant_status"]
            if grant_status == GRANT_ACTIVE and record["grant_expires_at"] <= now:
                grant_status = "expired"
            grant = {
                "grant_id": record["grant_id"],
                "status": grant_status,
                "expires_at": iso(record["grant_expires_at"]),
                "token": record["grant_token"] if (
                    grant_status == GRANT_ACTIVE and include_plan and viewer is not None
                    and viewer.key_id == record["requester_key_id"]) else None,
                "consumed_at": iso(record["consumed_at"]),
                "consumer_key_id": record["consumer_key_id"],
                "revoked_at": iso(record["revoked_at"]),
                "revoked_by_key_id": record["revoked_by_key_id"],
            }
        view = {
            "request_id": record["request_id"],
            "tenant_id": record["tenant_id"],
            "status": status,
            "plan_digest": record["plan_digest"],
            "gated_actions": record["gated_actions"],
            "actions": record["actions"],
            "note": record["note"],
            "requester_key_id": record["requester_key_id"],
            "created_at": iso(record["created_at"]),
            "expires_at": iso(record["expires_at"]),
            "decision": None if record["decided_at"] is None else {
                "decided_at": iso(record["decided_at"]),
                "approver_key_id": record["approver_key_id"],
                "reason": record["decision_reason"],
            },
            "grant": grant,
        }
        if include_plan:
            view["plan"] = record["plan"]
            view["plan_matches_digest"] = (
                record["plan"] is not None and _digest_or_none(record["plan"]) == record["plan_digest"])
        return view

    # ── approvals ──────────────────────────────────────────────────────────
    def request(self, principal: Principal, *, plan: Any, ttl_seconds: int,
                note: Optional[str]) -> dict[str, Any]:
        store = self._store()
        assessment = assess_for_approval(plan)
        if assessment.blocking:
            raise GovernanceError(
                422, "plan_not_approvable",
                "The plan has violations that no approval can clear.",
                {"violations": [asdict(item) for item in assessment.blocking]})
        if not assessment.approval_required:
            raise GovernanceError(422, "approval_not_required",
                                  "The plan passes policy without approval; submit it to POST /reason.")
        now = self.cp.clock()
        request_id = "apr_" + secrets.token_hex(16)
        gated = [dict(item) for item in assessment.gated_actions]
        actions = [dict(item) for item in assessment.actions]
        audit = self._audit("approval_requested", {
            "request_id": request_id,
            "tenant_id": principal.tenant_id,
            "requester_key_id": principal.key_id,
            "plan_digest": assessment.digest,
            "gated_actions": gated,
            "expires_at": now + ttl_seconds,
        })
        self._store_call("approval_request_not_persisted", {"request_id": request_id}, lambda: store.create({
            "request_id": request_id, "tenant_id": principal.tenant_id,
            "requester_key_id": principal.key_id, "plan_digest": assessment.digest,
            "plan": plan, "gated_actions": gated, "actions": actions, "note": note,
            "status": STATUS_PENDING, "created_at": now, "expires_at": now + ttl_seconds,
        }))
        return {"request_id": request_id, "status": STATUS_PENDING, "tenant_id": principal.tenant_id,
                "plan_digest": assessment.digest, "gated_actions": gated,
                "expires_at": iso(now + ttl_seconds), "audit": audit}

    def get(self, principal: Principal, request_id: str) -> dict[str, Any]:
        return self.view(self._record(self._store(), principal, request_id), viewer=principal)

    def list(self, principal: Principal, *, status: Optional[str], limit: int) -> dict[str, Any]:
        store = self._store()
        records = store.list(principal.tenant_id, status=status, now=self.cp.clock(), limit=limit)
        return {"tenant_id": principal.tenant_id,
                "approvals": [self.view(item, include_plan=False) for item in records]}

    def decide(self, principal: Principal, request_id: str, *, decision: str, digest: str,
               reason: str, grant_ttl_seconds: int) -> dict[str, Any]:
        store = self._store()
        keyring = self._keyring(sign=True) if decision == "approve" else None
        record = self._record(store, principal, request_id)
        now = self.cp.clock()
        if record["status"] != STATUS_PENDING:
            raise GovernanceError(409, "request_already_decided",
                                  f"The request is already {record['status']}.")
        if record["expires_at"] <= now:
            raise GovernanceError(409, "request_expired", "The request expired before a decision.")
        if record["requester_key_id"] == principal.key_id:
            raise GovernanceError(403, "separation_of_duties",
                                  "The credential that requested an approval cannot decide it.")
        if not hmac.compare_digest(digest.encode(), record["plan_digest"].encode()):
            raise GovernanceError(409, "plan_digest_mismatch",
                                  "plan_digest does not match the request; review the stored plan.")
        assessment = self._verified_request(record, principal)

        grant = None
        if decision == "approve":
            grant_id = "grt_" + secrets.token_hex(16)
            expires = int(now) + grant_ttl_seconds
            token = keyring.sign(TYP_APPROVAL_GRANT, {
                "iss": self._issuer(), "aud": AUDIENCE, "jti": grant_id, "sub": request_id,
                "tenant_id": principal.tenant_id, "plan_digest": assessment.digest,
                "action_count": len(assessment.actions),
                "approver": principal.key_id, "requester": record["requester_key_id"],
                "iat": int(now), "exp": expires,
            })
            if len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
                raise GovernanceError(500, "grant_too_large", "The signed grant exceeds the size limit.")
            grant = {"grant_id": grant_id, "token": token, "sha256": _sha256(token),
                     "expires_at": float(expires)}
        status = STATUS_APPROVED if decision == "approve" else STATUS_REJECTED
        reference = {"request_id": request_id, "tenant_id": principal.tenant_id,
                     "grant_id": grant and grant["grant_id"]}
        audit = self._audit("approval_decided", {
            **reference,
            "decision": status,
            "plan_digest": record["plan_digest"],
            "approver_key_id": principal.key_id,
            "requester_key_id": record["requester_key_id"],
            "reason_sha256": _sha256(reason),
            "grant_sha256": grant and grant["sha256"],
            "grant_expires_at": grant and grant["expires_at"],
        })
        # Fresh clock: the ledger work above takes time, and the store only
        # accepts the decision while the request is still unexpired.
        decided_at = self.cp.clock()
        stored = self._store_call("approval_decision_not_persisted", reference, lambda: store.decide(
            principal.tenant_id, request_id, status=status, decided_at=decided_at,
            approver_key_id=principal.key_id, reason=reason, grant=grant))
        if not stored:
            self._note("approval_decision_superseded", reference)
            latest = store.get(principal.tenant_id, request_id) or record
            if latest["status"] == STATUS_PENDING and latest["expires_at"] <= decided_at:
                raise GovernanceError(409, "request_expired", "The request expired before a decision.")
            raise GovernanceError(409, "request_already_decided",
                                  "Another decision took effect first.")
        return {
            "request_id": request_id, "status": status, "plan_digest": record["plan_digest"],
            "decided_at": iso(now),
            "grant": None if grant is None else {
                "grant_id": grant["grant_id"], "token": grant["token"],
                "expires_at": iso(grant["expires_at"]), "audience": AUDIENCE,
                "single_use": True,
            },
            "audit": audit,
        }

    def _verified_request(self, record: dict[str, Any], principal: Principal):
        """Re-derive the request from its stored plan before anyone decides it.

        The approver sees the stored plan, so it must hash to the stored digest,
        still be approvable, match the stored action summary, and have been
        created through the audited API. A row written straight into the store
        (for example with a leaked runtime database credential) fails here.
        """
        reference = {"request_id": record["request_id"], "tenant_id": principal.tenant_id}
        if record["plan"] is None:
            raise GovernanceError(409, "plan_unavailable",
                                  "The plan body was purged; this request can no longer be decided.")
        assessment = assess_for_approval(record["plan"])
        consistent = (
            assessment.digest == record["plan_digest"] and assessment.approvable
            and [dict(item) for item in assessment.gated_actions] == record["gated_actions"]
            and [dict(item) for item in assessment.actions] == record["actions"]
        )
        if not consistent:
            self._note("approval_request_integrity_failed", reference)
            raise GovernanceError(409, "request_integrity_failed",
                                  "The stored request does not match its plan; it cannot be decided.")
        requested = find_entry(
            self._entries(), GOVERNANCE_MODULE, "approval_requested",
            lambda p: p.get("request_id") == record["request_id"]
            and p.get("tenant_id") == principal.tenant_id
            and p.get("plan_digest") == record["plan_digest"]
            and p.get("requester_key_id") == record["requester_key_id"])
        if requested is None:
            self._note("approval_request_unaudited", reference)
            raise GovernanceError(409, "request_unaudited",
                                  "The request is not in the verified audit ledger; it cannot be decided.")
        return assessment

    def revoke(self, principal: Principal, request_id: str, *, reason: str) -> dict[str, Any]:
        store = self._store()
        record = self._record(store, principal, request_id)
        if record["grant_status"] != GRANT_ACTIVE:
            raise GovernanceError(409, "grant_not_active",
                                  f"There is no active grant (grant status: {record['grant_status']}).")
        reference = {"request_id": request_id, "tenant_id": principal.tenant_id,
                     "grant_id": record["grant_id"]}
        audit = self._audit("grant_revoked", {**reference, "revoked_by_key_id": principal.key_id,
                                              "reason_sha256": _sha256(reason)})
        now = self.cp.clock()
        revoked = self._store_call("grant_revocation_not_persisted", reference, lambda: store.revoke(
            principal.tenant_id, request_id, revoked_by_key_id=principal.key_id,
            reason=reason, now=now))
        if not revoked:
            self._note("grant_revocation_superseded", reference)
            raise GovernanceError(409, "grant_not_active", "The grant was consumed or revoked first.")
        return {"request_id": request_id, "grant_id": record["grant_id"],
                "grant_status": "revoked", "revoked_at": iso(now), "audit": audit}

    # ── grants ─────────────────────────────────────────────────────────────
    def redeem(self, principal: Principal, *, token: str, plan: Any, consume: bool) -> dict[str, Any]:
        store = self._store()
        keyring = self._keyring(sign=False)
        try:
            claims = keyring.verify(token, TYP_APPROVAL_GRANT)
        except SignatureInvalid as exc:
            raise GovernanceError(403, "grant_invalid", str(exc), {"reason": exc.code}) from None
        if set(claims) != _GRANT_CLAIMS or not all(
            isinstance(claims[name], str) for name in
            ("iss", "aud", "jti", "sub", "tenant_id", "plan_digest", "approver", "requester")
        ) or type(claims["exp"]) is not int or type(claims["action_count"]) is not int:
            raise GovernanceError(403, "grant_invalid", "Grant claims are malformed.",
                                  {"reason": "malformed_claims"})
        if claims["aud"] != AUDIENCE or claims["iss"] != self._issuer():
            raise GovernanceError(403, "grant_invalid", "Grant was issued for another audience or issuer.",
                                  {"reason": "wrong_audience_or_issuer"})
        if claims["tenant_id"] != principal.tenant_id:
            raise GovernanceError(403, "grant_tenant_mismatch",
                                  "The grant belongs to a different tenant.")
        now = self.cp.clock()
        if claims["exp"] <= now:
            raise GovernanceError(403, "grant_expired", "The grant has expired.")
        try:
            presented_digest = plan_digest(plan)
        except (TypeError, ValueError, RecursionError):
            raise GovernanceError(422, "plan_invalid", "The plan must be finite JSON.") from None
        if not hmac.compare_digest(presented_digest.encode(), claims["plan_digest"].encode()):
            raise GovernanceError(403, "grant_plan_mismatch",
                                  "The plan differs from the plan that was approved.")
        presented = assess_for_approval(plan)
        if presented.blocking:
            raise GovernanceError(403, "plan_not_approvable",
                                  "This plan contains actions no approval can authorize.")
        actions = [dict(item) for item in presented.actions]
        record = store.get_by_grant(principal.tenant_id, claims["jti"])
        if record is None or record["status"] != STATUS_APPROVED or not hmac.compare_digest(
                (record["grant_token"] or "").encode(), token.encode()):
            raise GovernanceError(403, "grant_unknown", "No stored grant matches this token.")
        if record["grant_status"] != GRANT_ACTIVE:
            raise GovernanceError(403, f"grant_{record['grant_status']}",
                                  f"The grant is {record['grant_status']}.")
        token_hash = _sha256(token)
        issued = find_entry(self._entries(), GOVERNANCE_MODULE, "approval_decided",
                            lambda p: p.get("grant_id") == claims["jti"]
                            and p.get("grant_sha256") == token_hash)
        if issued is None:
            raise GovernanceError(403, "grant_unaudited",
                                  "The grant's issuance is not in the verified audit ledger.")
        result = {
            "valid": True, "consumed": False, "grant_id": claims["jti"],
            "request_id": claims["sub"], "tenant_id": principal.tenant_id,
            "plan_digest": claims["plan_digest"], "actions": actions,
            "approver_key_id": claims["approver"], "expires_at": iso(float(claims["exp"])),
            "issuance_audit": {"index": issued.index, "hash": issued.hash},
        }
        if not consume:
            return result
        reference = {"grant_id": claims["jti"], "request_id": claims["sub"],
                     "tenant_id": principal.tenant_id}
        audit = self._audit("grant_redeemed", {**reference, "consumer_key_id": principal.key_id,
                                               "plan_digest": claims["plan_digest"]})
        # Fresh clock: a grant that expired during verification is not consumed.
        consumed_at = self.cp.clock()
        consumed = self._store_call("grant_redemption_not_persisted", reference, lambda: store.consume(
            principal.tenant_id, claims["jti"], principal.key_id, consumed_at))
        if not consumed:
            self._note("grant_redemption_superseded", reference)
            latest = store.get_by_grant(principal.tenant_id, claims["jti"]) or record
            if latest["grant_status"] == GRANT_ACTIVE and latest["grant_expires_at"] <= consumed_at:
                raise GovernanceError(403, "grant_expired", "The grant expired before it was used.")
            raise GovernanceError(403, f"grant_{latest['grant_status']}",
                                  f"The grant is {latest['grant_status']}.")
        return {**result, "consumed": True, "audit": audit,
                "execution": {"performed": False,
                              "authorized_once": [item["action_id"] for item in actions],
                              "note": "RHNS authorizes; the executor performs exactly this plan once."}}

    # ── audit evidence ─────────────────────────────────────────────────────
    def checkpoint(self) -> dict[str, Any]:
        keyring = self._keyring(sign=True)
        entries = self._entries()
        claims = checkpoint_claims(entries, issuer=self._issuer(), ledger=self._ledger_id(),
                                   now=self.cp.clock())
        return {"checkpoint": keyring.sign(TYP_AUDIT_CHECKPOINT, claims), "claims": claims}

    def verify_checkpoint(self, token: Any) -> dict[str, Any]:
        keyring = self._keyring(sign=False)
        try:
            claims = validate_claims(keyring.verify(token, TYP_AUDIT_CHECKPOINT))
        except SignatureInvalid as exc:
            raise GovernanceError(422, "checkpoint_invalid", str(exc), {"reason": exc.code}) from None
        if claims["ledger"] != self._ledger_id() or claims["iss"] != self._issuer():
            raise GovernanceError(422, "checkpoint_foreign", "The checkpoint is for another ledger.")
        return {**compare_with_ledger(claims, self._entries()), "ledger": claims["ledger"]}

    def consistency(self, from_size: int) -> dict[str, Any]:
        keyring = self._keyring(sign=True)
        entries = self._entries()
        if not 0 <= from_size <= len(entries):
            raise GovernanceError(422, "size_out_of_range",
                                  f"from_size must be between 0 and {len(entries)}.")
        claims = checkpoint_claims(entries, issuer=self._issuer(), ledger=self._ledger_id(),
                                   now=self.cp.clock())
        return {"from_size": from_size, "to_size": len(entries),
                "proof": build_consistency(entries, from_size),
                "checkpoint": keyring.sign(TYP_AUDIT_CHECKPOINT, claims)}

    def receipt(self, principal: Principal, index: int) -> dict[str, Any]:
        keyring = self._keyring(sign=True)
        entries = self._entries()
        payload = entries[index].payload if 0 <= index < len(entries) else None
        if not isinstance(payload, dict) or payload.get("tenant_id") != principal.tenant_id:
            raise GovernanceError(404, "receipt_not_found", "No audit entry with that index for this tenant.")
        claims = checkpoint_claims(entries, issuer=self._issuer(), ledger=self._ledger_id(),
                                   now=self.cp.clock())
        return build_receipt(entries, index, keyring.sign(TYP_AUDIT_CHECKPOINT, claims))

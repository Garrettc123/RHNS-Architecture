"""Which plans a human approval may unlock, and the digest an approval binds to.

The plan verifier rejects three kinds of action that a person can reasonably
authorize case by case:

* POLICY-005: the action is marked ``requires_human_approval``;
* POLICY-004: the action is marked ``external_effect``;
* POLICY-002 for an operation in :data:`APPROVABLE_OPERATIONS`
  (communications and external writes).

Everything else stays blocked, approval or not: schema errors, unknown
operations, and money movement, deletion, deployment or arbitrary execution
(:data:`NEVER_APPROVABLE_OPERATIONS`). Widening this list is a code change with
review, never configuration.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from symbolic.plan_verifier import BLOCKED_OPERATIONS, VerificationResult, Violation, verify_plan

APPROVABLE_OPERATIONS = frozenset({"send_email", "send_sms", "publish", "write_external"})
NEVER_APPROVABLE_OPERATIONS = BLOCKED_OPERATIONS - APPROVABLE_OPERATIONS
APPROVAL_CLEARABLE_RULES = frozenset({"POLICY-002", "POLICY-004", "POLICY-005"})


def canonical_plan_bytes(plan: Any) -> bytes:
    """Canonical JSON of a plan.

    For the plan schema (objects, arrays, strings and booleans; no numbers),
    this is byte-identical to RFC 8785 (JCS), so an executor in any language
    can recompute the digest.
    """
    return json.dumps(plan, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def plan_digest(plan: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_plan_bytes(plan)).hexdigest()


@dataclass(frozen=True)
class ApprovalAssessment:
    verification: VerificationResult
    blocking: tuple[Violation, ...]
    gated_actions: tuple[dict[str, Any], ...]
    actions: tuple[dict[str, str], ...]
    digest: str

    @property
    def approvable(self) -> bool:
        """Every violation can be cleared by a human, and at least one needs it."""
        return not self.blocking and bool(self.gated_actions)

    @property
    def approval_required(self) -> bool:
        return bool(self.gated_actions)


def assess_for_approval(plan: Any) -> ApprovalAssessment:
    verification = verify_plan(plan)
    raw_actions = plan.get("actions") if isinstance(plan, dict) else None
    operations: dict[str, str] = {}
    actions: list[dict[str, str]] = []
    if isinstance(raw_actions, list):
        for action in raw_actions:
            if isinstance(action, dict) and isinstance(action.get("action_id"), str):
                operation = action.get("operation")
                operations[action["action_id"]] = operation if isinstance(operation, str) else ""
                actions.append({"action_id": action["action_id"],
                                "operation": operations[action["action_id"]]})

    blocking: list[Violation] = []
    gated: dict[str, list[str]] = {}
    for violation in verification.violations:
        clearable = violation.rule_id in APPROVAL_CLEARABLE_RULES and violation.action_id is not None
        if clearable and violation.rule_id == "POLICY-002":
            clearable = operations.get(violation.action_id) in APPROVABLE_OPERATIONS
        if clearable:
            gated.setdefault(violation.action_id, []).append(violation.rule_id)
        else:
            blocking.append(violation)

    gated_actions = tuple(
        {"action_id": action_id, "operation": operations.get(action_id, ""),
         "rule_ids": sorted(rule_ids)}
        for action_id, rule_ids in gated.items()
    )
    try:
        digest = plan_digest(plan)
    except (TypeError, ValueError, RecursionError):
        digest = ""
        blocking.append(Violation("PLAN-001", "error", "Plan must be finite JSON.",
                                  "Submit a JSON object without non-finite numbers."))
    return ApprovalAssessment(verification, tuple(blocking), gated_actions, tuple(actions), digest)

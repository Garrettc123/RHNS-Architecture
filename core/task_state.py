"""Hierarchical task budgets and a fail-closed action lifecycle.

This module holds state and enforces transitions only. It never executes
actions or calls external services.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any


class BudgetExceeded(Exception):
    """A requested allocation exceeds what the parent has remaining."""


class InvalidTransition(Exception):
    """A lifecycle transition is not permitted or lacks required evidence."""


@dataclass(frozen=True)
class Budget:
    cost_cents: int
    tool_calls: int
    search_nodes: int
    depth: int

    def __post_init__(self) -> None:
        for name in ("cost_cents", "tool_calls", "search_nodes", "depth"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer.")

    def covers(self, other: "Budget") -> bool:
        return (
            self.cost_cents >= other.cost_cents
            and self.tool_calls >= other.tool_calls
            and self.search_nodes >= other.search_nodes
        )


class Task:
    """A task whose children can only draw from its remaining budget."""

    def __init__(self, task_id: str, budget: Budget, parent: "Task | None" = None) -> None:
        if not task_id or not task_id.strip():
            raise ValueError("task_id must be non-empty.")
        self.task_id = task_id
        self.remaining = budget
        self.parent = parent
        self.children: list[Task] = []

    def spawn_child(self, task_id: str, requested: Budget) -> "Task":
        if self.remaining.depth < 1:
            raise BudgetExceeded("Recursion depth exhausted.")
        if not self.remaining.covers(requested):
            raise BudgetExceeded("Requested allocation exceeds the parent's remaining budget.")
        allocation = replace(requested, depth=min(requested.depth, self.remaining.depth - 1))
        self.remaining = replace(
            self.remaining,
            cost_cents=self.remaining.cost_cents - allocation.cost_cents,
            tool_calls=self.remaining.tool_calls - allocation.tool_calls,
            search_nodes=self.remaining.search_nodes - allocation.search_nodes,
        )
        child = Task(task_id, allocation, parent=self)
        self.children.append(child)
        return child

    def consume(self, *, cost_cents: int = 0, tool_calls: int = 0, search_nodes: int = 0) -> None:
        spend = Budget(cost_cents, tool_calls, search_nodes, 0)
        if not self.remaining.covers(spend):
            raise BudgetExceeded("Spend exceeds this task's remaining budget.")
        self.remaining = replace(
            self.remaining,
            cost_cents=self.remaining.cost_cents - cost_cents,
            tool_calls=self.remaining.tool_calls - tool_calls,
            search_nodes=self.remaining.search_nodes - search_nodes,
        )


class ActionState(str, Enum):
    PROPOSED = "proposed"
    VALIDATED = "validated"
    AUTHORIZED = "authorized"
    DISPATCHED = "dispatched"
    OBSERVED = "observed"
    VERIFIED = "verified"
    REJECTED = "rejected"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    CANCELLED = "cancelled"


S = ActionState
_TRANSITIONS: dict[ActionState, frozenset[ActionState]] = {
    S.PROPOSED: frozenset({S.VALIDATED, S.REJECTED, S.CANCELLED}),
    S.VALIDATED: frozenset({S.AUTHORIZED, S.REJECTED, S.CANCELLED}),
    S.AUTHORIZED: frozenset({S.DISPATCHED, S.CANCELLED}),
    S.DISPATCHED: frozenset({S.OBSERVED, S.FAILED, S.INDETERMINATE}),
    S.INDETERMINATE: frozenset({S.OBSERVED, S.FAILED}),
    S.OBSERVED: frozenset({S.VERIFIED, S.FAILED}),
    S.VERIFIED: frozenset(),
    S.REJECTED: frozenset(),
    S.FAILED: frozenset(),
    S.CANCELLED: frozenset(),
}


def plan_hash(plan: Any) -> str:
    """Stable SHA-256 over canonical JSON of a plan."""
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ActionRecord:
    """Lifecycle of one action, bound to the exact plan and policy version validated."""

    def __init__(self, action_id: str) -> None:
        if not action_id or not action_id.strip():
            raise ValueError("action_id must be non-empty.")
        self.action_id = action_id
        self.state = ActionState.PROPOSED
        self.validated_plan_hash: str | None = None
        self.policy_version: str | None = None
        self.authorization_ref: str | None = None
        self.history: list[ActionState] = [ActionState.PROPOSED]

    def advance(
        self,
        new_state: ActionState,
        *,
        plan_hash_value: str | None = None,
        policy_version: str | None = None,
        authorization_ref: str | None = None,
    ) -> None:
        if new_state not in _TRANSITIONS[self.state]:
            raise InvalidTransition(f"{self.state.value} -> {new_state.value} is not permitted.")
        if new_state is ActionState.VALIDATED:
            if not plan_hash_value or not policy_version:
                raise InvalidTransition("Validation requires plan_hash_value and policy_version.")
            self.validated_plan_hash = plan_hash_value
            self.policy_version = policy_version
        elif new_state is ActionState.AUTHORIZED:
            if not authorization_ref:
                raise InvalidTransition("Authorization requires an authorization_ref.")
            self.authorization_ref = authorization_ref
        elif new_state is ActionState.DISPATCHED:
            if plan_hash_value != self.validated_plan_hash:
                raise InvalidTransition("Plan changed after validation; re-validate before dispatch.")
        self.state = new_state
        self.history.append(new_state)

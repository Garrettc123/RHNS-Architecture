"""Governed run controller: verify, authorize, dispatch, observe, verify outcome.

Every transition is written to the audit ledger BEFORE the state changes, so a
ledger failure stops progress (fail closed). The controller never performs side
effects itself: the caller supplies the executor for an approved action, and the
policy verifier still blocks every side-effecting operation type.
"""
from __future__ import annotations

from typing import Any, Callable

from core.task_state import (
    ActionRecord, ActionState, InvalidTransition, Task, plan_hash,
)
from symbolic.plan_verifier import VerificationResult, verify_plan

MODULE = "core.governed_run"


class GovernedRun:
    def __init__(self, ledger: Any, task: Task, *, tenant_id: str, policy_version: str) -> None:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id must be non-empty.")
        if not policy_version or not policy_version.strip():
            raise ValueError("policy_version must be non-empty.")
        self.ledger = ledger
        self.task = task
        self.tenant_id = tenant_id
        self.policy_version = policy_version
        self.plan: dict[str, Any] | None = None
        self.plan_digest: str | None = None
        self.records: dict[str, ActionRecord] = {}
        self.observations: dict[str, Any] = {}

    def _log(self, event: str, **fields: Any) -> None:
        self.ledger.record(MODULE, event, {
            "tenant_id": self.tenant_id,
            "task_id": self.task.task_id,
            "policy_version": self.policy_version,
            **fields,
        })

    def _record(self, action_id: str) -> ActionRecord:
        try:
            return self.records[action_id]
        except KeyError:
            raise InvalidTransition(f"Unknown action_id: {action_id}.") from None

    def submit(self, plan: Any) -> VerificationResult:
        if self.plan is not None:
            raise InvalidTransition("A plan was already submitted to this run.")
        result = verify_plan(plan)
        digest = plan_hash(plan) if result.approved else None
        self._log(
            "plan_submitted",
            plan_hash=digest,
            status=result.status,
            violation_rule_ids=[item.rule_id for item in result.violations],
        )
        if not result.approved:
            return result
        self.plan, self.plan_digest = plan, digest
        for action in plan["actions"]:
            record = ActionRecord(action["action_id"])
            self._log("action_validated", action_id=record.action_id, plan_hash=digest)
            record.advance(
                ActionState.VALIDATED, plan_hash_value=digest, policy_version=self.policy_version,
            )
            self.records[record.action_id] = record
        return result

    def authorize(self, action_id: str, authorization_ref: str) -> None:
        record = self._record(action_id)
        if record.state is not ActionState.VALIDATED:
            raise InvalidTransition(f"{record.state.value} -> authorized is not permitted.")
        if not authorization_ref:
            raise InvalidTransition("Authorization requires an authorization_ref.")
        self._log("action_authorized", action_id=action_id, authorization_ref=authorization_ref)
        record.advance(ActionState.AUTHORIZED, authorization_ref=authorization_ref)

    def dispatch(
        self, action_id: str, executor: Callable[[dict[str, Any]], Any], *, current_plan: Any = None,
    ) -> Any:
        record = self._record(action_id)
        if record.state is not ActionState.AUTHORIZED:
            raise InvalidTransition(f"{record.state.value} -> dispatched is not permitted.")
        presented = plan_hash(self.plan if current_plan is None else current_plan)
        if presented != record.validated_plan_hash:
            raise InvalidTransition("Plan changed after validation; re-validate before dispatch.")
        action = next(a for a in self.plan["actions"] if a["action_id"] == action_id)
        self.task.consume(tool_calls=1)
        self._log("action_dispatch_intent", action_id=action_id, plan_hash=presented,
                  authorization_ref=record.authorization_ref)
        record.advance(ActionState.DISPATCHED, plan_hash_value=presented)
        try:
            outcome = executor(dict(action))
            outcome_hash = plan_hash(outcome)
        except TimeoutError:
            self._log("action_indeterminate", action_id=action_id)
            record.advance(ActionState.INDETERMINATE)
            return None
        except Exception as exc:
            self._log("action_failed", action_id=action_id, error_type=type(exc).__name__)
            record.advance(ActionState.FAILED)
            return None
        self._log("action_observed", action_id=action_id, outcome_hash=outcome_hash)
        record.advance(ActionState.OBSERVED)
        self.observations[action_id] = outcome
        return outcome

    def reconcile(self, action_id: str, observation: Any = None, *, found: bool) -> None:
        """Resolve an indeterminate dispatch using an independent check of the target system."""
        record = self._record(action_id)
        if record.state is not ActionState.INDETERMINATE:
            raise InvalidTransition(f"{record.state.value} is not awaiting reconciliation.")
        if found:
            outcome_hash = plan_hash(observation)
            self._log("action_reconciled", action_id=action_id, found=True, outcome_hash=outcome_hash)
            record.advance(ActionState.OBSERVED)
            self.observations[action_id] = observation
        else:
            self._log("action_reconciled", action_id=action_id, found=False)
            record.advance(ActionState.FAILED)

    def verify_outcome(self, action_id: str, postcondition: Callable[[Any], bool]) -> bool:
        record = self._record(action_id)
        if record.state is not ActionState.OBSERVED:
            raise InvalidTransition(f"{record.state.value} -> verified is not permitted.")
        passed = bool(postcondition(self.observations[action_id]))
        self._log("outcome_checked", action_id=action_id, passed=passed)
        record.advance(ActionState.VERIFIED if passed else ActionState.FAILED)
        return passed

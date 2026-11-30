import pytest

from core.task_state import (
    ActionRecord, ActionState as S, Budget, BudgetExceeded, InvalidTransition, Task, plan_hash,
)

PLAN = {"goal": "g", "actions": [{"action_id": "a1", "operation": "read", "target": "t"}]}


def make_validated():
    rec = ActionRecord("a1")
    rec.advance(S.VALIDATED, plan_hash_value=plan_hash(PLAN), policy_version="p1")
    return rec


def test_child_cannot_exceed_parent():
    parent = Task("root", Budget(100, 10, 10, 2))
    with pytest.raises(BudgetExceeded):
        parent.spawn_child("c", Budget(101, 1, 1, 1))


def test_child_allocation_is_deducted_and_depth_shrinks():
    parent = Task("root", Budget(100, 10, 10, 2))
    child = parent.spawn_child("c", Budget(40, 4, 4, 5))
    assert parent.remaining == Budget(60, 6, 6, 2)
    assert child.remaining.depth == 1


def test_depth_exhaustion_stops_recursion():
    leaf = Task("root", Budget(10, 1, 1, 1)).spawn_child("c", Budget(1, 1, 1, 1))
    assert leaf.remaining.depth == 0
    with pytest.raises(BudgetExceeded):
        leaf.spawn_child("g", Budget(0, 0, 0, 0))


def test_consume_cannot_overspend():
    task = Task("t", Budget(5, 1, 1, 1))
    task.consume(cost_cents=5)
    with pytest.raises(BudgetExceeded):
        task.consume(cost_cents=1)


def test_negative_budget_rejected():
    with pytest.raises(ValueError):
        Budget(-1, 0, 0, 0)
    with pytest.raises(ValueError):
        Budget(True, 0, 0, 0)


def test_cannot_skip_authorization():
    rec = make_validated()
    with pytest.raises(InvalidTransition):
        rec.advance(S.DISPATCHED, plan_hash_value=plan_hash(PLAN))


def test_authorization_requires_reference():
    with pytest.raises(InvalidTransition):
        make_validated().advance(S.AUTHORIZED)


def test_changed_plan_blocks_dispatch():
    rec = make_validated()
    rec.advance(S.AUTHORIZED, authorization_ref="appr-1")
    changed = {**PLAN, "goal": "different"}
    with pytest.raises(InvalidTransition):
        rec.advance(S.DISPATCHED, plan_hash_value=plan_hash(changed))


def test_full_happy_path_and_terminal_state():
    rec = make_validated()
    rec.advance(S.AUTHORIZED, authorization_ref="appr-1")
    rec.advance(S.DISPATCHED, plan_hash_value=plan_hash(PLAN))
    rec.advance(S.OBSERVED)
    rec.advance(S.VERIFIED)
    with pytest.raises(InvalidTransition):
        rec.advance(S.FAILED)


def test_indeterminate_must_reconcile_before_verified():
    rec = make_validated()
    rec.advance(S.AUTHORIZED, authorization_ref="appr-1")
    rec.advance(S.DISPATCHED, plan_hash_value=plan_hash(PLAN))
    rec.advance(S.INDETERMINATE)
    with pytest.raises(InvalidTransition):
        rec.advance(S.VERIFIED)
    rec.advance(S.OBSERVED)


def test_plan_hash_is_order_independent():
    assert plan_hash({"a": 1, "b": 2}) == plan_hash({"b": 2, "a": 1})

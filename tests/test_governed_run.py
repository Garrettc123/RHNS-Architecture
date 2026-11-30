import pytest

from audit.ledger import AuditLedger
from core.governed_run import GovernedRun
from core.task_state import ActionState as S, Budget, BudgetExceeded, InvalidTransition, Task

PLAN = {"goal": "g", "actions": [{"action_id": "a1", "operation": "read", "target": "lead:1"}]}


def make_run(ledger=None, budget=Budget(100, 5, 5, 2)):
    return GovernedRun(ledger or AuditLedger(), Task("t1", budget), tenant_id="ten1", policy_version="p1")


def authorized_run(**kw):
    run = make_run(**kw)
    run.submit(PLAN)
    run.authorize("a1", "appr-1")
    return run


def events(run):
    return [e.event for e in run.ledger.entries]


def test_approved_plan_creates_validated_records_and_valid_chain():
    run = make_run()
    assert run.submit(PLAN).approved
    assert run.records["a1"].state is S.VALIDATED
    assert events(run) == ["plan_submitted", "action_validated"]
    assert run.ledger.verify_chain()


def test_rejected_plan_creates_no_records_but_is_logged():
    run = make_run()
    bad = {"goal": "g", "actions": [{"action_id": "a1", "operation": "charge", "target": "x"}]}
    assert not run.submit(bad).approved
    assert run.records == {}
    assert run.ledger.entries[0].payload["violation_rule_ids"]


def test_dispatch_without_authorization_never_calls_executor():
    run = make_run()
    run.submit(PLAN)
    called = []
    with pytest.raises(InvalidTransition):
        run.dispatch("a1", lambda a: called.append(a))
    assert called == []


def test_changed_plan_blocks_dispatch():
    run = authorized_run()
    called = []
    changed = {**PLAN, "goal": "other"}
    with pytest.raises(InvalidTransition):
        run.dispatch("a1", lambda a: called.append(a), current_plan=changed)
    assert called == []


def test_happy_path_ends_verified_with_ordered_events():
    run = authorized_run()
    out = run.dispatch("a1", lambda a: {"status": "open", "id": a["target"]})
    assert out["id"] == "lead:1"
    assert run.verify_outcome("a1", lambda o: o["status"] == "open")
    assert run.records["a1"].state is S.VERIFIED
    assert events(run) == [
        "plan_submitted", "action_validated", "action_authorized",
        "action_dispatch_intent", "action_observed", "outcome_checked",
    ]
    assert run.ledger.verify_chain()


def test_failed_postcondition_marks_failed():
    run = authorized_run()
    run.dispatch("a1", lambda a: {"status": "closed"})
    assert not run.verify_outcome("a1", lambda o: o["status"] == "open")
    assert run.records["a1"].state is S.FAILED


def raise_timeout(_):
    raise TimeoutError


def test_timeout_is_indeterminate_blocks_retry_until_reconciled():
    run = authorized_run()
    assert run.dispatch("a1", raise_timeout) is None
    assert run.records["a1"].state is S.INDETERMINATE
    with pytest.raises(InvalidTransition):
        run.dispatch("a1", lambda a: {})
    with pytest.raises(InvalidTransition):
        run.verify_outcome("a1", lambda o: True)
    run.reconcile("a1", {"status": "open"}, found=True)
    assert run.records["a1"].state is S.OBSERVED


def test_reconcile_not_found_fails():
    run = authorized_run()
    run.dispatch("a1", raise_timeout)
    run.reconcile("a1", found=False)
    assert run.records["a1"].state is S.FAILED


def test_executor_exception_marks_failed_and_logs_type_only():
    run = authorized_run()

    def boom(_):
        raise RuntimeError("secret detail")

    assert run.dispatch("a1", boom) is None
    assert run.records["a1"].state is S.FAILED
    assert run.ledger.entries[-1].payload["error_type"] == "RuntimeError"
    assert "secret" not in str(run.ledger.entries[-1].payload)


def test_non_json_outcome_is_failed_not_observed():
    run = authorized_run()
    run.dispatch("a1", lambda a: {1, 2})
    assert run.records["a1"].state is S.FAILED


def test_budget_exhaustion_blocks_before_executor():
    run = authorized_run(budget=Budget(10, 0, 0, 1))
    called = []
    with pytest.raises(BudgetExceeded):
        run.dispatch("a1", lambda a: called.append(a))
    assert called == [] and run.records["a1"].state is S.AUTHORIZED


def test_ledger_failure_fails_closed_before_execution():
    class FailingLedger(AuditLedger):
        def record(self, module, event, payload):
            if event == "action_dispatch_intent":
                raise OSError("disk full")
            return super().record(module, event, payload)

    run = authorized_run(ledger=FailingLedger())
    called = []
    with pytest.raises(OSError):
        run.dispatch("a1", lambda a: called.append(a))
    assert called == [] and run.records["a1"].state is S.AUTHORIZED


def test_second_submit_is_rejected():
    run = make_run()
    run.submit(PLAN)
    with pytest.raises(InvalidTransition):
        run.submit(PLAN)

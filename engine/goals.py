"""Recursive goal planner with hard constraints and an independent simulator.

A problem is plain data:
  facts        list[str]   true now
  goal         list[str]   must be true at the end
  operators    list of {id, operation, target, needs, adds, removes, cost}
  never        list[list[str]]  fact sets that may never hold together
  max_cost     number

Goal regression builds the tree (goal -> operator -> its needs -> ...). If that
greedy recursion fails or breaks a constraint, uniform-cost search over states
takes over. It is complete up to ``max_states``. Nothing is executed.
"""
from __future__ import annotations

import heapq
import itertools
import math
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Tuple

from symbolic.plan_verifier import MAX_ACTIONS, verify_plan

MAX_OPERATORS = 100
MAX_FACTS = 200


@dataclass(frozen=True)
class Operator:
    id: str
    operation: str
    target: str
    needs: FrozenSet[str]
    adds: FrozenSet[str]
    removes: FrozenSet[str]
    cost: float


@dataclass(frozen=True)
class Problem:
    facts: FrozenSet[str]
    goal: FrozenSet[str]
    operators: Tuple[Operator, ...]
    never: Tuple[FrozenSet[str], ...]
    max_cost: float


def _facts(value: Any, name: str) -> FrozenSet[str]:
    if not isinstance(value, list) or len(value) > MAX_FACTS or not all(
            isinstance(v, str) and 0 < len(v) <= 200 for v in value):
        raise ValueError(f"{name} must be a list of at most {MAX_FACTS} short strings")
    return frozenset(value)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        f = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite non-negative number") from exc
    if not math.isfinite(f) or f < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return f


def parse_problem(raw: Dict[str, Any]) -> Problem:
    if not isinstance(raw, dict) or set(raw) - {"facts", "goal", "operators", "never", "max_cost"}:
        raise ValueError("problem has missing or unsupported fields")
    ops_raw = raw.get("operators")
    if not isinstance(ops_raw, list) or not 1 <= len(ops_raw) <= MAX_OPERATORS:
        raise ValueError(f"operators must be a list of 1-{MAX_OPERATORS} items")
    ops, ids = [], set()
    for o in ops_raw:
        if not isinstance(o, dict) or set(o) - {"id", "operation", "target", "needs", "adds", "removes", "cost"}:
            raise ValueError("operator has unsupported fields")
        if not all(isinstance(o.get(k), str) and o[k].strip() for k in ("id", "operation", "target")):
            raise ValueError("operator id, operation and target must be non-empty strings")
        if o["id"] in ids:
            raise ValueError(f"duplicate operator id {o['id']!r}")
        ids.add(o["id"])
        ops.append(Operator(o["id"], o["operation"], o["target"], _facts(o.get("needs", []), "needs"),
                            _facts(o.get("adds", []), "adds"), _facts(o.get("removes", []), "removes"),
                            _number(o.get("cost", 1), "cost")))
    never = raw.get("never", [])
    if not isinstance(never, list) or len(never) > 100:
        raise ValueError("never must be a list of at most 100 fact sets")
    never_sets = tuple(_facts(n, "never") for n in never)
    if not all(never_sets):
        raise ValueError("never entries must not be empty")
    goal = _facts(raw.get("goal"), "goal")
    if not goal:
        raise ValueError("goal must not be empty")
    return Problem(_facts(raw.get("facts", []), "facts"), goal, tuple(ops), never_sets,
                   _number(raw["max_cost"], "max_cost") if "max_cost" in raw else math.inf)


def _ok(state: FrozenSet[str], p: Problem) -> bool:
    return not any(n <= state for n in p.never)


def _step(state: FrozenSet[str], op: Operator) -> FrozenSet[str]:
    return (state - op.removes) | op.adds


def simulate(p: Problem, plan: List[str]) -> Tuple[bool, str]:
    """Independent replay of a plan, by operator id, from the initial facts."""
    by_id = {o.id: o for o in p.operators}
    state, cost = set(p.facts), 0.0
    for n in p.never:
        if n <= state:
            return False, f"initial facts already violate {sorted(n)}"
    for i, op_id in enumerate(plan):
        op = by_id[op_id]
        missing = op.needs - state
        if missing:
            return False, f"step {i + 1} {op_id} lacks {sorted(missing)}"
        state = (state - op.removes) | op.adds
        cost += op.cost
        if not math.isfinite(cost):
            return False, f"step {i + 1} {op_id} produced non-finite cost"
        for n in p.never:
            if n <= state:
                return False, f"step {i + 1} {op_id} violates {sorted(n)}"
    if not p.goal <= state:
        return False, f"goal facts missing: {sorted(p.goal - state)}"
    if cost > p.max_cost:
        return False, f"cost {cost:g} exceeds limit {p.max_cost:g}"
    return True, "ok"


def _regress(p: Problem, usable: List[Operator]):
    """Greedy recursive decomposition with backtracking over operator choice."""
    calls = 0

    def achieve(fact, state, plan, stack):
        nonlocal calls
        calls += 1
        if fact in state:
            return state, plan, {"goal": fact, "via": "already true"}
        if fact in stack or calls > 5000 or len(plan) >= MAX_ACTIONS:
            return None
        for op in sorted((o for o in usable if fact in o.adds), key=lambda o: (o.cost, o.id)):
            s, pl, kids = state, plan, []
            for need in sorted(op.needs):
                got = achieve(need, s, pl, stack | {fact})
                if got is None:
                    break
                s, pl, node = got
                kids.append(node)
            else:
                nxt = _step(s, op)
                if op.needs <= s and _ok(nxt, p) and len(pl) < MAX_ACTIONS:
                    return nxt, pl + [op.id], {"goal": fact, "via": op.id, "subgoals": kids}
        return None

    state, plan, tree = p.facts, [], []
    for fact in sorted(p.goal):
        got = achieve(fact, state, plan, frozenset())
        if got is None:
            return None
        state, plan, node = got
        tree.append(node)
    return plan, tree


def _uniform_cost(p: Problem, usable: List[Operator], max_states: int):
    """Return (plan or None, exhausted). exhausted=True proves no plan exists."""
    tie = itertools.count()
    heap = [(0.0, 0, next(tie), p.facts, ())]
    best = {}
    while heap:
        cost, depth, _, state, plan = heapq.heappop(heap)
        # Keep a state again only if it was reached in fewer steps (length is capped).
        if best.get(state, math.inf) <= depth:
            continue
        best[state] = depth
        if p.goal <= state:
            return list(plan), True
        if len(best) > max_states:
            return None, False
        if depth >= MAX_ACTIONS:
            continue
        for op in usable:
            if op.needs <= state and math.isfinite(cost + op.cost) and cost + op.cost <= p.max_cost:
                nxt = _step(state, op)
                if best.get(nxt, math.inf) > depth + 1 and _ok(nxt, p):
                    heapq.heappush(heap, (cost + op.cost, depth + 1, next(tie), nxt, plan + (op.id,)))
    return None, True


def plan_goal(raw: Dict[str, Any], max_states: int = 20_000) -> Dict[str, Any]:
    p = parse_problem(raw)
    blocked, usable = [], []
    for o in p.operators:
        check = verify_plan({"goal": "check", "actions": [
            {"action_id": o.id, "operation": o.operation, "target": o.target}]})
        if check.approved:
            usable.append(o)
        else:
            blocked.append({"id": o.id, "rules": [v.rule_id for v in check.violations]})

    result = {"verdict": "BLOCKED", "reason": "", "method": None, "cost": None, "plan": [],
              "goal_tree": [], "excluded_operators": blocked, "executed": False}
    if not _ok(p.facts, p):
        return {**result, "reason": "initial facts already violate a constraint"}

    plan, tree, method = None, [], "recursive_decomposition"
    got = _regress(p, usable)
    if got is not None and simulate(p, got[0])[0]:
        plan, tree = got
    else:
        method = "state_search"
        plan, exhausted = _uniform_cost(p, usable, max_states)
        if plan is None:
            why = (f"proved: no permitted plan of {MAX_ACTIONS} steps or fewer exists" if exhausted
                   else f"no plan found within {max_states} states")
            return {**result, "reason": why, "method": method}
    ok, why = simulate(p, plan)
    by_id = {o.id: o for o in p.operators}
    actions = [{"action_id": f"step-{i + 1}", "operation": by_id[op].operation, "target": by_id[op].target}
               for i, op in enumerate(plan)]
    if not ok:
        return {**result, "reason": f"simulator rejected the plan: {why}", "method": method}
    if actions and not verify_plan({"goal": "; ".join(sorted(p.goal))[:1000], "actions": actions}).approved:
        return {**result, "reason": "policy gate rejected the plan", "method": method}
    # action_id stays short and bounded for the gate; "operator" says which supplied operator each step uses.
    steps = [{**a, "operator": op} for a, op in zip(actions, plan)]
    return {**result, "verdict": "APPROVED", "reason": "simulator and policy gate both passed",
            "method": method, "cost": sum(by_id[op].cost for op in plan), "plan": steps, "goal_tree": tree}

"""Engine: operations, search, decomposition, oversight, skills, planner and API."""
import numpy as np
import pytest
from fastapi.testclient import TestClient

import main
from audit.ledger import AuditLedger
from engine import benchmark, pieces, service
from engine.goals import parse_problem, plan_goal, simulate
from engine.ops import OP_NAMES, apply_op, run_program, to_grid
from engine.policy import NeuralPolicy, UniformPolicy, applicable
from engine.skills import SkillLibrary
from engine.solver import OversightAgent, Solver, TaskEnvelope, verify
from memory.store import SQLiteMemoryStore

TOKEN = "0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def no_picture_search(monkeypatch):
    """These tests cover the Python engine. tests/test_pieces.py covers the picture search."""
    monkeypatch.setattr(pieces, "available", lambda: False)


def grid(rows):
    return to_grid(rows)


def make_pairs(program, inputs):
    return tuple((g, run_program(program, g)) for g in map(grid, inputs))


INPUTS = [[[1, 0, 0], [0, 2, 0], [0, 0, 0]],
          [[0, 3, 0], [0, 0, 0], [4, 0, 0]],
          [[5, 5, 0], [0, 0, 0], [0, 0, 6]]]


# ── operations ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [[], [[]], [[1, 2], [3]], [[10]], [[-1]], [[1.5]], [[True]], [[0] * 31]])
def test_to_grid_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        to_grid(bad)


def test_ops_preserve_types_and_refuse_impossible_inputs():
    g = grid([[1, 2], [3, 0]])
    for name in OP_NAMES:
        out = apply_op(name, g)
        assert out is None or (out.dtype == np.int8 and max(out.shape) <= 30)
    assert apply_op("recolor_7_1", g) is None          # colour absent
    assert apply_op("keep_largest", g) is None          # no unique largest object
    assert apply_op("scale2", np.zeros((16, 16), np.int8)) is None  # would exceed 30


def test_split_program_overlays_lowest_colour_first_and_refuses_unknown_colours():
    program = ["split", [], {"1": ["seq", ["roll_right"]], "2": ["seq", []]}]
    out = run_program(program, grid([[1, 2, 0]]))
    assert out.tolist() == [[0, 1, 0]]  # colour 1 wins the shared cell
    assert run_program(program, grid([[3, 0, 0]])) is None


# ── search, decomposition and oversight ─────────────────────────────────────

def test_solver_finds_and_verifies_a_two_step_program():
    program = ["seq", ["flip_h", "gravity_down"]]
    train = make_pairs(program, INPUTS[:2])
    query = grid(INPUTS[2])
    result = Solver(UniformPolicy(), split=False).solve(TaskEnvelope(train, (query,), budget=6000))
    assert result.verdict == "APPROVED"
    assert verify(result.program, train)
    assert result.outputs == [run_program(program, query).tolist()]
    assert result.steps <= 6000


def test_budget_is_a_hard_limit_and_failure_is_blocked():
    train = make_pairs(["seq", ["transpose", "scale2", "hollow", "flip_v"]], INPUTS)
    result = Solver(UniformPolicy(), split=False).solve(TaskEnvelope(train, (), budget=40))
    assert result.verdict == "BLOCKED"
    assert result.program is None and result.outputs is None
    assert result.steps <= 40


def test_identity_task_needs_no_search():
    train = tuple((grid(g), grid(g)) for g in INPUTS)
    result = Solver(UniformPolicy()).solve(TaskEnvelope(train, (grid(INPUTS[0]),)))
    assert result.verdict == "APPROVED" and result.steps == 0


def test_colour_layers_are_solved_as_separate_subgoals():
    program = ["split", [], {"1": ["seq", ["roll_right"]], "2": ["seq", ["gravity_down"]]}]
    inputs = [[[1, 0, 2, 0], [0, 0, 0, 1], [2, 0, 0, 0]],
              [[0, 1, 0, 0], [2, 0, 1, 0], [0, 0, 0, 2]],
              [[1, 2, 0, 0], [0, 0, 0, 0], [0, 1, 0, 2]]]
    train = make_pairs(program, inputs[:2])
    query = grid(inputs[2])
    result = Solver(NeuralPolicy()).solve(TaskEnvelope(train, (query,), budget=3000))
    assert result.verdict == "APPROVED"
    assert result.outputs == [run_program(program, query).tolist()]


def test_oversight_flags_when_consistent_programs_disagree():
    flip, rot = ["seq", ["flip_h"]], ["seq", ["rot180"]]
    q = grid([[1, 0], [0, 0]])
    program, answers, agreement = Solver._answer([(flip, 1.0), (rot, 1.0)], [q])
    assert agreement == pytest.approx(0.5) and len(answers) == 2
    env = TaskEnvelope(((grid([[1, 0], [1, 0]]), grid([[0, 1], [0, 1]])),), (q,))
    assert OversightAgent().judge(env, program, agreement)[0] == "FLAGGED"


def test_oversight_blocks_a_program_that_fails_independent_replay():
    env = TaskEnvelope(((grid([[1, 0]]), grid([[0, 1]])),))
    assert OversightAgent().judge(env, ["seq", ["flip_v"]], 1.0)[0] == "BLOCKED"


# ── learned policy ───────────────────────────────────────────────────────────

def test_policy_is_a_distribution_over_applicable_ops_only():
    a, b = grid(INPUTS[0]), grid(INPUTS[1])
    idx, logp = NeuralPolicy().log_probs([a], [b])
    assert set(idx.tolist()) == set(applicable([a], [b]).tolist())
    assert np.exp(logp).sum() == pytest.approx(1.0, abs=1e-4)
    assert np.exp(logp).min() > 0  # the floor keeps every op reachable


def test_policy_falls_back_to_uniform_for_grids_it_was_not_trained_on():
    big = np.ones((20, 20), np.int8)
    idx, logp = NeuralPolicy().log_probs([big], [big])
    assert np.allclose(logp, logp[0])


# ── skills and memory ────────────────────────────────────────────────────────

def test_skills_are_adopted_only_when_validation_improves():
    lib = SkillLibrary()
    for i in range(4):
        lib.solutions[f"t{i}"] = {"program": ["seq", ["rot90", "flip_h", "hollow", "trim"]], "candidates": []}
    report = lib.improve(lambda: (1, -50.0) if lib.skills else (1, -40.0))
    assert not report["adopted"] and lib.skills == {}
    report = lib.improve(lambda: (2, -50.0) if lib.skills else (1, -40.0))
    assert report["adopted"] and ("rot90", "flip_h", "hollow") in lib.skills


def test_solutions_and_skills_persist_per_tenant():
    store = SQLiteMemoryStore(":memory:")
    lib = SkillLibrary(store=store, tenant_id="acme")
    lib.record("fp1", ["seq", ["flip_h"]], [(["seq", ["flip_h"]], 1.0)])
    for i in range(3):
        lib.solutions[f"x{i}"] = {"program": ["seq", ["rot90", "flip_h", "hollow"]], "candidates": []}
    lib.improve(lambda: (1, 0.0) if lib.skills else (0, 0.0))
    again = SkillLibrary(store=store, tenant_id="acme")
    assert again.recall("fp1")["program"] == ["seq", ["flip_h"]]
    assert ("rot90", "flip_h", "hollow") in again.skills
    assert SkillLibrary(store=store, tenant_id="other").recall("fp1") is None


def test_recalled_solution_is_reverified_before_use():
    lib = SkillLibrary()
    train = make_pairs(["seq", ["flip_h"]], INPUTS[:2])
    env = TaskEnvelope(train, (grid(INPUTS[2]),), budget=3000)
    lib.solutions[env.fingerprint()] = {"program": ["seq", ["flip_v"]],
                                        "candidates": [[["seq", ["flip_v"]], 1.0]]}
    result = Solver(NeuralPolicy(), lib).solve(env)
    assert result.verdict == "APPROVED" and result.program == ["seq", ["flip_h"]]


# ── goal planner ─────────────────────────────────────────────────────────────

def lead_problem(**extra):
    problem = {
        "facts": ["lead_received"],
        "goal": ["proposal_drafted"],
        "operators": [
            {"id": "qualify", "operation": "classify", "target": "lead",
             "needs": ["lead_received"], "adds": ["qualified"]},
            {"id": "price", "operation": "calculate", "target": "quote",
             "needs": ["qualified"], "adds": ["priced"]},
            {"id": "draft", "operation": "draft", "target": "proposal",
             "needs": ["priced"], "adds": ["proposal_drafted"]},
            {"id": "email", "operation": "send_email", "target": "customer",
             "needs": ["lead_received"], "adds": ["proposal_drafted"], "cost": 0.1},
        ],
    }
    problem.update(extra)
    return problem


def test_planner_decomposes_recursively_and_never_uses_blocked_operations():
    result = plan_goal(lead_problem())
    assert result["verdict"] == "APPROVED"
    assert result["method"] == "recursive_decomposition"
    assert [a["operation"] for a in result["plan"]] == ["classify", "calculate", "draft"]
    assert result["excluded_operators"][0]["id"] == "email"
    assert result["goal_tree"][0]["via"] == "draft"
    assert result["executed"] is False


def test_planner_falls_back_to_search_when_goal_by_goal_recursion_gets_stuck():
    # Achieving g1 first consumes "a", which g2 also needs. Recursion goal by goal
    # cannot recover; uniform-cost search over whole states orders the steps correctly.
    problem = {
        "facts": ["a"], "goal": ["g1", "g2"],
        "operators": [
            {"id": "first", "operation": "read", "target": "x", "needs": ["a"], "adds": ["g1"], "removes": ["a"]},
            {"id": "second", "operation": "read", "target": "y", "needs": ["a"], "adds": ["g2"]},
        ],
    }
    result = plan_goal(problem)
    assert result["verdict"] == "APPROVED" and result["method"] == "state_search"
    assert [a["operator"] for a in result["plan"]] == ["second", "first"]
    assert [a["action_id"] for a in result["plan"]] == ["step-1", "step-2"]


def test_planner_backtracks_past_an_operator_that_breaks_a_constraint():
    problem = {
        "facts": ["a"], "goal": ["done"],
        "never": [["dirty", "done"]],
        "operators": [
            {"id": "fast", "operation": "propose", "target": "x", "needs": ["a"], "adds": ["done", "dirty"], "cost": 1},
            {"id": "slow1", "operation": "read", "target": "x", "needs": ["a"], "adds": ["b"], "cost": 2},
            {"id": "slow2", "operation": "propose", "target": "x", "needs": ["b"], "adds": ["done"], "cost": 2},
        ],
    }
    result = plan_goal(problem)
    assert result["verdict"] == "APPROVED" and result["cost"] == 4
    assert [a["operator"] for a in result["plan"]] == ["slow1", "slow2"]


def test_planner_proves_when_no_permitted_plan_exists():
    result = plan_goal(lead_problem(operators=lead_problem()["operators"][3:]))
    assert result["verdict"] == "BLOCKED" and result["reason"].startswith("proved")


def test_planner_respects_cost_limit():
    assert plan_goal(lead_problem(max_cost=2))["verdict"] == "BLOCKED"


def test_simulator_rejects_unmet_preconditions():
    ok, why = simulate(parse_problem(lead_problem()), ["draft"])
    assert not ok and "lacks" in why


@pytest.mark.parametrize("bad", [
    {}, {"goal": ["x"], "operators": []}, {"goal": ["x"], "operators": [{"id": "a"}]},
    lead_problem(extra=1), lead_problem(max_cost=float("nan")), lead_problem(never=[[]]),
])
def test_planner_rejects_malformed_problems(bad):
    with pytest.raises(ValueError):
        plan_goal(bad)


# ── HTTP API ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", TOKEN)
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("RHNS_MEMORY_DB_PATH", raising=False)
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(service, "_solver", None)
    main.rate_limiter.reset()
    yield TestClient(main.app)
    main.rate_limiter.reset()


def solve_body():
    train = make_pairs(["seq", ["transpose"]], INPUTS[:2])
    return {"train": [{"input": a.tolist(), "output": b.tolist()} for a, b in train],
            "test": [INPUTS[2]], "budget": 2000}


def test_engine_endpoints_require_a_token(client, monkeypatch):
    assert client.post("/engine/solve", json=solve_body()).status_code == 401
    assert client.post("/engine/plan", json=lead_problem()).status_code == 401
    monkeypatch.delenv("RHNS_API_TOKEN")
    assert client.post("/engine/solve", json=solve_body(), headers=AUTH).status_code == 503


def test_engine_solve_answers_and_audits(client):
    response = client.post("/engine/solve", json=solve_body(), headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] == "APPROVED"
    assert body["outputs"] == [np.array(INPUTS[2]).T.tolist()]
    assert body["execution"]["performed"] is False
    assert body["audit"]["chain_valid"] is True
    entry = main.ledger.entries[-1]
    assert entry.module == "engine.solver" and entry.payload["program_sha256"] == body["program_sha256"]


def test_engine_solve_rejects_bad_requests_without_auditing(client):
    for bad in ({"train": []}, {**solve_body(), "budget": 10**6}, {**solve_body(), "x": 1},
                {"train": [{"input": [[11]], "output": [[1]]}]}):
        assert client.post("/engine/solve", json=bad, headers=AUTH).status_code == 422
    assert main.ledger.entries == []


def test_engine_plan_answers_and_audits(client):
    response = client.post("/engine/plan", json=lead_problem(), headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] == "APPROVED"
    assert body["approval_scope"] == "plan_only_not_execution_authorization"
    assert main.ledger.entries[-1].payload["excluded_operators"] == ["email"]


def test_engine_refuses_to_answer_when_the_audit_chain_is_broken(client):
    client.post("/engine/plan", json=lead_problem(), headers=AUTH)
    main.ledger.entries[0].hash = "tampered"
    assert client.post("/engine/plan", json=lead_problem(), headers=AUTH).status_code == 503


# ── learned rules (cell rules, halves, object picks, tiles) ─────────────────

from engine import objects, rules, tiles  # noqa: E402


def _touch_two(g):
    """Background cells enclosed by other colours become 4; everything else stays."""
    from engine.rules import _enclosed
    g = np.array(g)
    out = g.copy()
    out[_enclosed(g)] = 4
    return out.tolist()


RULE_INPUTS = [[[1, 1, 1, 0, 0], [1, 0, 1, 0, 3], [1, 1, 1, 0, 0], [0, 0, 0, 0, 0]],
               [[0, 2, 2, 2, 2], [0, 2, 0, 0, 2], [0, 2, 2, 2, 2], [3, 0, 0, 0, 0]],
               [[3, 3, 3, 0], [3, 0, 3, 0], [3, 0, 3, 0], [3, 3, 3, 0], [0, 0, 0, 1]]]


def test_cell_rule_is_learned_checked_and_replayed():
    train = [(grid(g), grid(_touch_two(g))) for g in RULE_INPUTS[:2]]
    query = grid(RULE_INPUTS[2])
    found = rules.induce(train, [query])
    assert found, "an enclosed-cell rule should explain these examples"
    program, outs = found[0]
    assert program[0] == "rule" and verify(program, train)
    assert outs[0].tolist() == _touch_two(RULE_INPUTS[2])
    assert run_program(program, query).tolist() == _touch_two(RULE_INPUTS[2])


def test_cell_rule_abstains_on_unseen_evidence():
    train = [(grid(g), grid(_touch_two(g))) for g in RULE_INPUTS[:2]]
    unseen = grid([[7, 7, 7], [7, 0, 7], [7, 7, 7]])  # colour 7 never appears in the examples
    assert rules.induce(train, [unseen]) == []


def test_solver_falls_back_to_a_rule_and_oversight_replays_it():
    train = tuple((grid(g), grid(_touch_two(g))) for g in RULE_INPUTS[:2])
    query = grid(RULE_INPUTS[2])
    result = Solver(UniformPolicy(), split=False).solve(TaskEnvelope(train, (query,), budget=300))
    assert result.verdict == "APPROVED" and result.program[0] == "rule"
    assert result.outputs == [_touch_two(RULE_INPUTS[2])]
    assert any(c.method == "rules" and c.solved for c in result.trace.children)
    assert Solver(UniformPolicy(), split=False, rules=False).solve(
        TaskEnvelope(train, (query,), budget=300)).verdict == "BLOCKED"


def test_stored_rule_is_not_reused_for_another_query():
    """Rules that can't answer a query are dropped before the vote, so the vote holds for that query only."""
    train = ((grid([[1, 2, 1], [0, 1, 0], [1, 2, 2]]), grid([[1, 2, 1], [0, 1, 3], [1, 2, 2]])),
             (grid([[0, 1, 0], [0, 0, 2], [0, 2, 0]]), grid([[0, 1, 3], [0, 3, 2], [3, 2, 3]])))
    one, other = grid([[0, 2, 1], [2, 2, 1], [2, 2, 0]]), grid([[2, 1, 2], [1, 0, 0], [0, 0, 0]])

    def ask(solver, query):
        return solver.solve(TaskEnvelope(train, (query,), budget=1))
    solver = Solver(UniformPolicy(), SkillLibrary(), split=False)
    first = ask(solver, one)
    assert first.verdict == "APPROVED" and first.program[0] == "rule"
    assert ask(solver, other).verdict == ask(Solver(UniformPolicy(), split=False), other).verdict == "FLAGGED"
    again = ask(solver, one)
    assert [c.method for c in again.trace.children] == ["memory"] and again.outputs == first.outputs


def test_tampered_rule_fails_independent_replay():
    train = [(grid(g), grid(_touch_two(g))) for g in RULE_INPUTS[:2]]
    program, _ = rules.induce(train, [grid(RULE_INPUTS[2])])[0]
    bad = ["rule", [], {**program[2], "table": [[k, 9] for k, _ in program[2]["table"]]}]
    env = TaskEnvelope(tuple(train))
    assert OversightAgent().judge(env, bad, 1.0)[0] == "BLOCKED"
    with pytest.raises(ValueError):
        run_program(["rule", [], {"features": "nonsense", "table": []}], grid(RULE_INPUTS[0]))


def test_smallest_sufficient_evidence_learner():
    # Output: cell becomes 3 where the cell to its left is 1, else stays.
    def f(g):
        g = np.array(g)
        out = g.copy()
        out[:, 1:][g[:, :-1] == 1] = 3
        return out.tolist()
    ins = [[[1, 0, 0], [0, 1, 0], [0, 0, 0]], [[0, 1, 0], [1, 0, 0], [0, 0, 1]], [[1, 0, 1], [0, 0, 0], [0, 1, 0]]]
    train = [(grid(g), grid(f(g))) for g in ins[:2]]
    found = rules.atom_induce(train, [grid(ins[2])])
    assert found and all(verify(p, train) for p, _ in found)
    assert found[0][1][0].tolist() == f(ins[2])


def test_halves_rule_learns_a_logical_combination():
    def pair(left, right):
        sep = [[row_l + [5] + row_r for row_l, row_r in zip(left, right)]]
        both = [[2 if a and b else 0 for a, b in zip(lr, rr)] for lr, rr in zip(left, right)]
        return grid(sep[0]), grid(both)
    a = pair([[1, 0], [1, 1]], [[1, 1], [0, 1]])
    b = pair([[0, 1], [1, 0]], [[1, 1], [1, 1]])
    q, want = pair([[1, 1], [0, 0]], [[1, 0], [1, 0]])
    found = rules.halves_induce([a, b, pair([[0, 0], [1, 1]], [[1, 0], [0, 1]])], [q])
    assert found and found[0][1][0].tolist() == want.tolist()
    tiny = [(grid([[1, 0]]), grid([[1]])), (grid([[0, 1]]), grid([[0]]))]
    assert rules.halves_induce(tiny, [grid([[1]])]) == []  # one column has no two halves


def test_object_pick_cuts_out_the_largest_object():
    def task(g, big):
        return grid(g), grid(big)
    a = task([[1, 1, 0, 0], [1, 1, 0, 2], [0, 0, 0, 0], [3, 0, 0, 0]], [[1, 1], [1, 1]])
    b = task([[0, 0, 4, 0], [5, 0, 4, 0], [0, 0, 4, 0], [0, 6, 0, 0]], [[4], [4], [4]])
    q = grid([[7, 0, 0], [0, 8, 8], [0, 8, 8]])
    found = objects.pick_induce([a, b], [q])
    assert found and any(o[0].tolist() == [[8, 8], [8, 8]] for _, o in found)
    assert all(verify(p, [a, b]) for p, _ in found)


def test_self_similar_tiles():
    def kron(g):
        g = np.array(g)
        h, w = g.shape
        out = np.zeros((h * h, w * w), dtype=int)
        for i in range(h):
            for j in range(w):
                if g[i, j]:
                    out[i * h:(i + 1) * h, j * w:(j + 1) * w] = g
        return out.tolist()
    ins = [[[1, 0], [0, 1]], [[2, 2], [0, 2]], [[0, 3], [3, 0]]]
    train = [(grid(g), grid(kron(g))) for g in ins[:2]]
    found = tiles.tiles_induce(train, [grid(ins[2])])
    assert found and any(o[0].tolist() == kron(ins[2]) for _, o in found)


def test_rule_answers_are_json_through_the_api(client):
    train = [{"input": g, "output": _touch_two(g)} for g in RULE_INPUTS[:2]]
    response = client.post("/engine/solve", json={"train": train, "test": [RULE_INPUTS[2]], "budget": 300},
                           headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] == "APPROVED" and body["program"][0] == "rule"
    assert body["outputs"] == [_touch_two(RULE_INPUTS[2])]


@pytest.mark.parametrize("system", ["no_policy", "no_split", "search", "rules", "skills", "pictures", "repo_lats"])
def test_every_benchmark_system_runs(system):
    rows = benchmark._system(system, benchmark.suite(5, 1, [("flat", 1)]), 400, {})
    assert benchmark.summarize(rows)["correct"] == 1

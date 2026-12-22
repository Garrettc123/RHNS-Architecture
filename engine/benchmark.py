"""Held-out benchmark and ablations.

python -m engine.benchmark [--n 60] [--budget 2000] [--arc DIR] [--out FILE]

Every system gets the same tasks and the same step budget. Tasks are synthetic
and drawn from this engine's own op set, so solve rates are NOT general
reasoning scores. ``--arc`` points at a checkout of fchollet/ARC-AGI data/.
"""
from __future__ import annotations

import argparse
import json
import random
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from engine.ops import OP_NAMES, run_ops, to_grid
from engine.policy import NeuralPolicy, UniformPolicy, applicable
from engine.skills import SkillLibrary
from engine.solver import Solver, TaskEnvelope
from engine.tasks import Task, make_task
from reasoning.lats import LATS

FAMILIES = [("flat", 1), ("flat", 2), ("flat", 3), ("flat", 4), ("motif", 4), ("split", 1), ("split", 2)]


def suite(seed: int, n: int, families=FAMILIES):
    rng = random.Random(seed)
    return [make_task(rng, f, k, f"{f}{k}-{i}") for f, k in families for i in range(n)]


def run_solver(solver: Solver, task: Task, budget: int) -> dict:
    start = time.perf_counter()
    r = solver.solve(TaskEnvelope(tuple(task.train), tuple(q for q, _ in task.test), budget))
    right = r.outputs is not None and all(np.array_equal(np.array(o), t) for o, (_, t) in zip(r.outputs, task.test))
    return {"family": f"{task.family}{task.length or ''}", "answered": r.verdict == "APPROVED",
            "flagged": r.verdict == "FLAGGED", "correct": right, "steps": r.steps,
            "ms": (time.perf_counter() - start) * 1000, "id": task.task_id}


def run_repo_lats(task: Task, budget: int) -> dict:
    """The repository's LATS class with a real generator and a cell-match critic."""
    start, steps = time.perf_counter(), 0
    ins, outs = [a for a, _ in task.train], [b for _, b in task.train]

    class Spent(Exception):
        pass
    best = {"score": -1.0, "ops": []}

    def ops_of(state):
        return state.split("|")[1:]

    def generate(state):
        cur = [run_ops(ops_of(state), g) for g in ins]
        if any(g is None for g in cur):
            return []
        return [f"{state}|{OP_NAMES[i]}" for i in applicable(cur, outs)]

    def critic(state):
        nonlocal steps
        if steps >= budget or best["score"] == 1.0:
            raise Spent
        steps += 1
        score = 0.0
        for g, b in zip(ins, outs):
            o = run_ops(ops_of(state), g)
            if o is not None:
                score += 0.2 if o.shape != b.shape else 0.5 + 0.5 * float((o == b).mean())
                score -= 0.2 if o.shape != b.shape else 0.0
        score /= len(ins)
        if score > best["score"]:
            best.update(score=score, ops=ops_of(state))
        return score
    try:
        LATS(generate, critic, max_depth=5, n_expansions=len(OP_NAMES), budget=budget).search("root")
    except Spent:
        pass
    solved = best["score"] == 1.0
    right = solved and all((o := run_ops(best["ops"], q)) is not None and np.array_equal(o, t) for q, t in task.test)
    return {"family": f"{task.family}{task.length or ''}", "answered": solved, "flagged": False, "correct": right,
            "steps": steps, "ms": (time.perf_counter() - start) * 1000, "id": task.task_id}


def summarize(rows) -> dict:
    n, answered = len(rows), sum(r["answered"] for r in rows)
    return {"n": n, "correct": sum(r["correct"] for r in rows), "accuracy": sum(r["correct"] for r in rows) / n,
            "answered": answered, "precision": sum(r["correct"] for r in rows) / answered if answered else None,
            "flagged": sum(r["flagged"] for r in rows), "mean_steps": float(np.mean([r["steps"] for r in rows])),
            "median_ms": float(np.median([r["ms"] for r in rows]))}


def learn_skills(budget: int, n: int, families, log=print) -> tuple:
    """Solve a practice stream, mine skills, adopt only if a validation set improves."""
    lib = SkillLibrary()
    solver = Solver(NeuralPolicy(), lib)
    for t in suite(7001, n, families):
        run_solver(solver, t, budget)
    val = suite(7002, max(10, n // 3), families)

    def score():
        probe = SkillLibrary()
        probe.skills = lib.skills
        rows = [run_solver(Solver(NeuralPolicy(), probe), t, budget) for t in val]
        return sum(r["correct"] for r in rows), -float(np.mean([r["steps"] for r in rows]))
    report = lib.improve(score)
    return lib.skills, report


def _system(name: str, tasks, budget: int, skills):
    if name == "repo_lats":
        return [run_repo_lats(t, budget) for t in tasks]
    lib = None
    if name == "full":
        lib = SkillLibrary()
        lib.skills = skills
    policy = UniformPolicy() if name == "no_policy" else NeuralPolicy()
    solver = Solver(policy, lib, split=name != "no_split", rules=name != "no_rules")
    if lib:  # benchmark tasks must not teach later benchmark tasks
        lib.record = lambda *a: None
    return [run_solver(solver, t, budget) for t in tasks]


def load_arc(path: Path):
    for f in sorted(path.glob("*.json")):
        raw = json.loads(f.read_text())
        pairs = {k: [(to_grid(p["input"]), to_grid(p["output"])) for p in raw[k]] for k in ("train", "test")}
        yield Task(f.stem, pairs["train"], pairs["test"], "arc")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--budget", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=424242)
    ap.add_argument("--arc", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    report = {"budget": a.budget, "per_family": a.n, "seed": a.seed, "systems": {}}

    with ProcessPoolExecutor() as pool:
        for label, fams in (("uniform_stream", [("flat", 3), ("flat", 4)]), ("motif_stream", [("motif", 4)])):
            skills, rep = learn_skills(a.budget, 90, fams)
            report[label] = {**rep, "learned": [list(s) for s in skills]}
            print(label, json.dumps(rep), flush=True)
        tasks = suite(a.seed, a.n)
        names = ["repo_lats", "no_policy", "no_split", "no_rules", "no_skills", "full"]
        jobs = [(n, pool.submit(_system, n, tasks, a.budget, skills)) for n in names]
        for name, job in jobs:
            rows = job.result()
            fams = sorted({r["family"] for r in rows})
            report["systems"][name] = {"all": summarize(rows),
                                       **{f: summarize([r for r in rows if r["family"] == f]) for f in fams}}
            print(f"{name:<10}", *(f"{f}={report['systems'][name][f]['accuracy']:.2f}" for f in ["all", *fams]),
                  f"steps={report['systems'][name]['all']['mean_steps']:.0f} "
                  f"precision={report['systems'][name]['all']['precision']}", flush=True)
        if a.arc:
            report["arc_agi_1"] = {}
            for split in ("training", "evaluation"):
                arc = list(load_arc(a.arc / split))
                report["arc_agi_1"][split] = {}
                for system in ("no_rules", "no_skills"):
                    chunks = [pool.submit(_system, system, arc[i::8], a.budget, {}) for i in range(8)]
                    rows = [r for c in chunks for r in c.result()]
                    s = {**summarize(rows), "solved": sorted(r["id"] for r in rows if r["correct"])}
                    report["arc_agi_1"][split][system] = s
                    print(f"ARC-AGI-1 {split} {system}: {s['correct']}/{s['n']} correct, "
                          f"{s['answered']} answered", flush=True)
    if a.out:
        a.out.write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()

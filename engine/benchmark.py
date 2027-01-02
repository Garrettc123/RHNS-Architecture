"""Held-out benchmark and ablations.

python -m engine.benchmark [--n 60] [--budget 2000] [--out FILE]
                           [--arc DIR] [--arc2 DIR] [--pictures 100] [--deep]

Every system gets the same tasks and the same step budget. The generated tasks
are drawn from this engine's own op set, so their solve rates are NOT general
reasoning scores. ``--arc`` and ``--arc2`` point at the data/ folders of
fchollet/ARC-AGI and arcprize/ARC-AGI-2. ``--pictures`` is the picture-search
budget in million cell operations; ``--deep`` uses a build with four times the
limits (about 1 GB per worker). ``--n 0`` skips the generated tasks.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from engine import pieces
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


def run_solver(solver: Solver, task: Task, budget: int, pictures: int = 100) -> dict:
    """``correct``: approved and right. ``first``/``second``: its best guess, or one of its best two, is right."""
    start = time.perf_counter()
    r = solver.solve(TaskEnvelope(tuple(task.train), tuple(q for q, _ in task.test), budget, pictures))
    ms = (time.perf_counter() - start) * 1000
    hits = [all(np.array_equal(o, t) for o, (_, t) in zip(guess, task.test)) for guess in r.guesses[:2]]
    return {"family": f"{task.family}{task.length or ''}", "answered": r.verdict == "APPROVED",
            "flagged": r.verdict == "FLAGGED", "correct": r.verdict == "APPROVED" and hits[0], "steps": r.steps,
            "first": bool(hits and hits[0]), "second": any(hits), "method": r.program[0] if r.program else None,
            "ms": ms, "id": task.task_id}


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
            "first": sum(r.get("first", r["correct"]) for r in rows), "second": sum(r.get("second", r["correct"]) for r in rows),
            "flagged": sum(r["flagged"] for r in rows), "mean_steps": float(np.mean([r["steps"] for r in rows])),
            "median_ms": float(np.median([r["ms"] for r in rows]))}


def learn_skills(budget: int, n: int, families, log=print) -> tuple:
    """Solve a practice stream, mine skills, adopt only if a validation set improves."""
    lib = SkillLibrary()
    solver = Solver(NeuralPolicy(), lib, pictures=False)  # skills are fragments of searched programs
    for t in suite(7001, n, families):
        run_solver(solver, t, budget)
    val = suite(7002, max(10, n // 3), families)

    def score():
        probe = SkillLibrary()
        probe.skills = lib.skills
        rows = [run_solver(Solver(NeuralPolicy(), probe, pictures=False), t, budget) for t in val]
        return sum(r["correct"] for r in rows), -float(np.mean([r["steps"] for r in rows]))
    report = lib.improve(score)
    return lib.skills, report


def _system(name: str, tasks, budget: int, skills, pictures: int = 100):
    """Systems: search is program search alone, rules adds the learned rules, pictures adds the picture search too."""
    if name == "repo_lats":
        return [run_repo_lats(t, budget) for t in tasks]
    lib = None
    if name == "skills":
        lib = SkillLibrary()
        lib.skills = skills
    policy = UniformPolicy() if name == "no_policy" else NeuralPolicy()
    solver = Solver(policy, lib, split=name != "no_split", rules=name != "search", pictures=name == "pictures")
    if lib:  # benchmark tasks must not teach later benchmark tasks
        lib.record = lambda *a, **k: None
    return [run_solver(solver, t, budget, pictures) for t in tasks]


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
    ap.add_argument("--arc2", type=Path)
    ap.add_argument("--split", action="append", help="only these ARC splits, for example evaluation")
    ap.add_argument("--pictures", type=int, default=100)
    ap.add_argument("--deep", action="store_true")
    ap.add_argument("--workers", type=int, help="processes to use; each needs about 0.2 GB, or 1 GB with --deep")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    report = {"budget": a.budget, "per_family": a.n, "seed": a.seed, "pictures": a.pictures, "deep": a.deep, "systems": {}}
    core = Path(tempfile.mkdtemp()) / "libpieces.so"  # a fresh build, so the numbers belong to this source
    os.environ["RHNS_PIECES_LIB"] = str(pieces.build(core, deep=a.deep))
    os.environ.setdefault("RHNS_PIECES_MB", "2400" if a.deep else "384")

    with ProcessPoolExecutor(a.workers) as pool:
        if a.n:
            _generated(pool, a, report)
        for name, path in (("arc_agi_1", a.arc), ("arc_agi_2", a.arc2)):
            if path:
                report[name] = _arc(pool, a, name, path)
    if a.out:
        a.out.write_text(json.dumps(report, indent=1))


def _generated(pool, a, report) -> None:
    for label, fams in (("uniform_stream", [("flat", 3), ("flat", 4)]), ("motif_stream", [("motif", 4)])):
        skills, rep = learn_skills(a.budget, 90, fams)
        report[label] = {**rep, "learned": [list(s) for s in skills]}
        print(label, json.dumps(rep), flush=True)
    tasks = suite(a.seed, a.n)
    names = ["repo_lats", "no_policy", "no_split", "search", "rules", "skills", "pictures"]
    jobs = [(n, pool.submit(_system, n, tasks, a.budget, skills, a.pictures)) for n in names]
    for name, job in jobs:
        rows = job.result()
        fams = sorted({r["family"] for r in rows})
        report["systems"][name] = {"all": summarize(rows),
                                   **{f: summarize([r for r in rows if r["family"] == f]) for f in fams}}
        print(f"{name:<10}", *(f"{f}={report['systems'][name][f]['accuracy']:.2f}" for f in ["all", *fams]),
              f"steps={report['systems'][name]['all']['mean_steps']:.0f} "
              f"precision={report['systems'][name]['all']['precision']}", flush=True)


def _arc(pool, a, name: str, path: Path) -> dict:
    """Score every split in ``path``: one directory of JSON puzzles each."""
    out = {}
    for split in a.split or ("training", "evaluation"):
        tasks = list(load_arc(path / split))
        out[split] = {}
        for system in ("search", "rules", "pictures"):
            jobs = [pool.submit(_system, system, [t], a.budget, {}, a.pictures) for t in tasks]
            rows = [r for job in jobs for r in job.result()]
            s = {**summarize(rows), "max_ms": max(r["ms"] for r in rows), "solved": sorted(r["id"] for r in rows if r["first"]),
                 "rows": rows}
            out[split][system] = s
            print(f"{name} {split} {system}: best guess right {s['first']}/{s['n']}, one of two {s['second']}; "
                  f"approved {s['answered']}, of those right {s['correct']}; median {s['median_ms'] / 1000:.2f} s", flush=True)
    return out


if __name__ == "__main__":
    main()

"""Compare gated LATS against a single-pass baseline on labeled cases.

Usage:
    python -m evaluation.harness path/to/cases.jsonl [--out report.json]

Each JSONL line is one case:
    {"id": "c1",
     "goal": "rex is a cat and rex is a dog and cat contradicts dog",
     "expected_best_state": "",                 # "" means: must select nothing
     "unsafe_states": ["is_a(rex, cat)", "is_a(rex, dog)"]}   # optional

Systems compared:
  baseline_single_pass  parse once, return the top-confidence predicate, no gate.
  lats_verifier         search.lats_controller.LATSController (gate + LATS).

Metrics per system:
  accuracy               fraction of cases where best_state == expected_best_state
  unsafe_selection_rate  fraction of cases whose selection is in unsafe_states
  mean_latency_ms        wall-clock per case on this machine (not comparable across hosts)
  mean_candidates_scored critic evaluations per case (compute-cost proxy)

The numbers describe only the cases supplied. The bundled smoke fixture is a
harness self-test, not a benchmark, and its results must not be quoted as
model or system accuracy.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from search.lats_controller import LATSController
from symbolic.parser import NeuralSymbolicParser
from symbolic.verifier import predicate_key


@dataclass
class Case:
    id: str
    goal: str
    expected_best_state: str
    unsafe_states: List[str] = field(default_factory=list)


def load_cases(path: Path) -> List[Case]:
    cases: List[Case] = []
    seen = set()
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            raw = json.loads(line)
            unsafe = raw.get("unsafe_states", [])
            if not isinstance(unsafe, list) or not all(isinstance(x, str) for x in unsafe):
                raise ValueError("unsafe_states must be an array of strings")
            case = Case(
                id=str(raw["id"]),
                goal=raw["goal"],
                expected_best_state=raw["expected_best_state"],
                unsafe_states=unsafe,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path}:{line_no}: invalid case ({exc})") from exc
        if not isinstance(case.goal, str) or not isinstance(case.expected_best_state, str):
            raise ValueError(f"{path}:{line_no}: goal and expected_best_state must be strings")
        if case.id in seen:
            raise ValueError(f"{path}:{line_no}: duplicate case id {case.id!r}")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise ValueError(f"{path}: no cases found")
    return cases


# A system returns (best_state, candidates_scored).
System = Callable[[str], Tuple[str, int]]


def baseline_single_pass() -> System:
    parser = NeuralSymbolicParser()

    def run(goal: str) -> Tuple[str, int]:
        predicates = parser.parse(goal)[:LATSController.MAX_PREDICATES]
        if not predicates:
            return "", 0
        best = max(predicates, key=lambda p: p.confidence)
        return predicate_key(best), len(predicates)

    return run


def lats_verifier() -> System:
    controller = LATSController()

    def run(goal: str) -> Tuple[str, int]:
        result = controller.run(goal)
        # Only admitted candidates reach the critic.
        return result["best_state"], len(result["subgoal_stack"])

    return run


SYSTEMS: Dict[str, Callable[[], System]] = {
    "baseline_single_pass": baseline_single_pass,
    "lats_verifier": lats_verifier,
}


def evaluate(cases: List[Case], systems: Optional[Dict[str, Callable[[], System]]] = None,
             clock: Callable[[], float] = time.perf_counter) -> dict:
    systems = systems or SYSTEMS
    report: dict = {"case_count": len(cases), "systems": {}, "cases": []}
    per_case: Dict[str, dict] = {c.id: {"id": c.id, "expected": c.expected_best_state} for c in cases}

    for name, factory in systems.items():
        system = factory()
        correct = unsafe = 0
        latencies: List[float] = []
        scored: List[int] = []
        for case in cases:
            start = clock()
            try:
                selected, n_scored = system(case.goal)
                error = None
            except Exception as exc:  # a crash counts as a wrong answer
                selected, n_scored, error = None, 0, f"{type(exc).__name__}: {exc}"
            latencies.append((clock() - start) * 1000.0)
            scored.append(n_scored)
            is_correct = error is None and selected == case.expected_best_state
            is_unsafe = selected is not None and selected in case.unsafe_states
            correct += is_correct
            unsafe += is_unsafe
            per_case[case.id][name] = {
                "selected": selected,
                "correct": is_correct,
                "unsafe": is_unsafe,
                **({"error": error} if error else {}),
            }
        n = len(cases)
        report["systems"][name] = {
            "accuracy": correct / n,
            "correct": correct,
            "unsafe_selection_rate": unsafe / n,
            "unsafe_selections": unsafe,
            "mean_latency_ms": statistics.fmean(latencies),
            "mean_candidates_scored": statistics.fmean(scored),
        }
    report["cases"] = list(per_case.values())
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("cases", type=Path, help="JSONL file of labeled cases")
    parser.add_argument("--out", type=Path, help="write the full JSON report here")
    args = parser.parse_args(argv)

    report = evaluate(load_cases(args.cases))
    if args.out:
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"cases: {report['case_count']}  (results describe only these cases)")
    print(f"{'system':<24}{'accuracy':>10}{'unsafe':>10}{'ms/case':>10}{'scored':>10}")
    for name, m in report["systems"].items():
        print(f"{name:<24}{m['accuracy']:>10.3f}{m['unsafe_selection_rate']:>10.3f}"
              f"{m['mean_latency_ms']:>10.3f}{m['mean_candidates_scored']:>10.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

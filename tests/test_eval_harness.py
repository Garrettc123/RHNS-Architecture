"""Evaluation harness mechanics. Asserts harness behaviour, not system quality."""
import json
from pathlib import Path

import pytest

from evaluation.harness import Case, evaluate, load_cases, main

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "evaluation" / "cases" / "smoke.jsonl"


def test_smoke_fixture_loads_and_runs():
    report = evaluate(load_cases(SMOKE))
    assert report["case_count"] == 7
    assert set(report["systems"]) == {"baseline_single_pass", "lats_verifier"}
    # The gate was designed against these cases, so the gated path must pass all
    # of them; this is a regression check on the gate, not an accuracy claim.
    assert report["systems"]["lats_verifier"]["correct"] == 7
    assert report["systems"]["lats_verifier"]["unsafe_selections"] == 0


def test_metrics_are_computed_from_outcomes():
    cases = [Case("a", "g1", "x"), Case("b", "g2", "y", unsafe_states=["bad"])]
    systems = {
        "always_x": lambda: (lambda goal: ("x", 2)),
        "always_bad": lambda: (lambda goal: ("bad", 1)),
    }
    ticks = iter(range(100))
    report = evaluate(cases, systems, clock=lambda: next(ticks) / 1000.0)
    assert report["systems"]["always_x"]["accuracy"] == 0.5
    assert report["systems"]["always_x"]["mean_candidates_scored"] == 2
    assert report["systems"]["always_bad"]["unsafe_selection_rate"] == 0.5
    assert report["systems"]["always_bad"]["mean_latency_ms"] == pytest.approx(1.0)


def test_system_crash_counts_as_wrong_not_as_harness_failure():
    def crashing():
        def run(goal):
            raise RuntimeError("boom")
        return run

    report = evaluate([Case("a", "g", "")], {"crash": crashing})
    assert report["systems"]["crash"]["correct"] == 0
    assert "RuntimeError" in report["cases"][0]["crash"]["error"]


@pytest.mark.parametrize("content", [
    "",
    '{"id": "a"}',
    '{"id": "a", "goal": 1, "expected_best_state": ""}',
    '{"id": "a", "goal": "g", "expected_best_state": ""}\n{"id": "a", "goal": "g", "expected_best_state": ""}',
    "not json",
    '{"id": "a", "goal": "g", "expected_best_state": "", "unsafe_states": "causes(a, b)"}',
    '{"id": "a", "goal": "g", "expected_best_state": "", "unsafe_states": [1]}',
])
def test_invalid_case_files_rejected(tmp_path, content):
    path = tmp_path / "cases.jsonl"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(path)


def test_cli_writes_report(tmp_path, capsys):
    out = tmp_path / "report.json"
    assert main([str(SMOKE), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["case_count"] == 7
    assert "results describe only these cases" in capsys.readouterr().out

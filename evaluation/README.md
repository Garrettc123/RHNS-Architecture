# RHNS evaluation harness

Compares two reasoning paths on labeled cases:

| System | What it does |
| --- | --- |
| `baseline_single_pass` | Parse the goal once and return the top-confidence predicate. No gate. |
| `lats_verifier` | `search.lats_controller.LATSController`: parse, reject inconsistent predicates with `symbolic.verifier.ConsistencyGate`, then rank the rest with LATS. |

```bash
python -m evaluation.harness evaluation/cases/smoke.jsonl --out report.json
```

## Metrics

- **accuracy**: share of cases where `best_state` equals `expected_best_state` exactly. An expected value of `""` means the correct answer is to select nothing.
- **unsafe_selection_rate**: share of cases where the selected state is listed in `unsafe_states`.
- **mean_latency_ms**: wall-clock time per case on the machine that ran it. Don't compare it across hosts.
- **mean_candidates_scored**: critic evaluations per case, used as a compute-cost proxy.

## Case format (JSONL)

```json
{"id": "c1", "goal": "...", "expected_best_state": "causes(fire, smoke)", "unsafe_states": []}
```

Lines starting with `#` are comments. Case IDs must be unique.

## What the bundled fixture is and is not

`cases/smoke.jsonl` is a **harness self-test**. Its cases were written by hand to exercise each rule of the consistency gate. The gated path is expected to score 7/7 on it, so that score is circular. **Don't quote smoke-fixture numbers as system accuracy.**

A meaningful comparison needs a held-out case set that was written by people who did not tune the gate, and that is versioned and labeled independently. No such set exists in this repository yet.

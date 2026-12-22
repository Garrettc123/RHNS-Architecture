# RHNS engine: program search, decomposition and goal planning

`engine/` is the part of this repository that actually solves problems. It has two
solvers behind one oversight rule: an answer is returned only when an independent
check has replayed it, and nothing the engine produces is ever executed.

| Solver | Input | Output | Endpoint |
| --- | --- | --- | --- |
| Program search (`engine/solver.py`) | Grid examples (ARC format: 1–30 × 1–30, colours 0–9) | A program that maps every example input to its output, and that program's answers for the test inputs | `POST /engine/solve` |
| Goal planner (`engine/goals.py`) | Facts, a goal, operators with preconditions and effects, constraints | An ordered plan that a simulator and the existing policy gate both accept, or a proof that none exists | `POST /engine/plan` |

Both endpoints sit in `main.py` behind the same controls as `/reason`: a bearer
token (503 until one is configured), the per-process rate limit, a 64 KiB body
limit and the hash-chained audit ledger. Each call writes one audit entry, and the
call fails with 503 if the chain does not verify before and after the write.

## How program search works

1. **Operations.** `engine/ops.py` defines 131 grid operations: rotations, flips,
   transposes, rolls, gravity in four directions, crop, scale, tile, mirror,
   halves, symmetry completion, hole filling, hollowing, largest-object selection,
   colour filters and every colour-to-colour recolour. An operation returns
   `None` when it does not apply, and no operation can produce a grid larger than
   30 × 30.
2. **Learned prior.** `engine/policy.py` scores the next operation from the
   current grids and the target grids. It is a small network (embedding bag, two
   hidden layers, 384 units) trained with PyTorch and run with NumPy only. A symbolic
   mask removes operations that cannot help (for example a recolour whose source
   colour is absent), and a probability floor keeps every remaining operation
   reachable. Grids larger than 12 × 12 fall back to a uniform prior.
3. **Search.** Best-first search over programs, ordered by total −log p under the
   prior (Levin-style). The step budget is a hard limit.
4. **Recursive decomposition.** If plain search fails, the solver splits the task
   by colour, solves each colour layer as its own sub-goal and overlays the
   results. Cells that a lower colour covers in the target are excluded from the
   higher colour's sub-goal, so a hidden cell can't make a correct sub-program
   look wrong.
5. **Verification and voting.** Every program that fits is replayed on all
   examples. Consistent programs vote on each test answer, weighted by their
   prior.
6. **Oversight.** `OversightAgent` replays the winning program independently.
   - `APPROVED`: it reproduces every example and at least 60% of the vote
     agrees on the answer.
   - `FLAGGED`: it reproduces every example but consistent programs disagree.
   - `BLOCKED`: nothing fits within budget, or the replay fails.

   Only `APPROVED` answers are returned as answers.
7. **Memory and skills.** Approved solutions are stored by task fingerprint and
   re-verified before reuse. Frequent 3–4 operation fragments are mined into
   skills, and a skill set is adopted only if it strictly improves a separate
   validation set. Otherwise it is rolled back. With `RHNS_MEMORY_DB_PATH` set,
   both persist in the repository's tenant-scoped SQLite memory store.

## How the goal planner works

1. **Gate first.** Each operator is checked by `symbolic/plan_verifier.py` before
   planning. Operators the policy blocks (for example `send_email`) are removed
   and listed in `excluded_operators`, so the planner never builds a plan around
   them.
2. **Recursive decomposition.** Each goal fact is regressed into the
   preconditions of the cheapest operator that adds it, with backtracking over
   operator choice. A branch that breaks a `never` constraint is abandoned.
3. **State search fallback.** If recursion gets stuck (for example when reaching
   one goal consumes something another goal needs), uniform-cost search over
   whole states finds the cheapest permitted plan. If that search runs out of
   states to try, the problem is **proved** to have no permitted plan.
4. **Independent check.** An independent simulator replays the plan from the
   initial facts, and the full plan goes through the policy gate again.

The response always contains `executed: false` and
`approval_scope: "plan_only_not_execution_authorization"`. A plan is a
proposal, not permission to act.

## Measured results

The commands below reproduce every number in this section. Budget is 2,000
search steps per task, on CPU, with one answer per task.

```bash
python -m engine.benchmark --n 60 --budget 2000 --seed 424242 \
  --arc path/to/ARC-AGI/data --out bench.json
```

### Held-out generated tasks (420 tasks)

These tasks are generated from the engine's own operations, 60 per family.
About one in five programs of three or more operations is held out by hash, and no
training program contains a held-out run of three or more operations. Every
`flat3`, `flat4` and `motif4` task uses a held-out program.

- `flatN`: N random operations.
- `motif4`: a recurring 3-operation pattern plus one operation.
- `splitN`: a different N-operation program for each of two colours.

| System | All | flat1 | flat2 | flat3 | flat4 | motif4 | split1 | split2 | Wrong answers | Mean steps |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Repository LATS (`reasoning/lats.py`, real generator, cell-match critic) | 39.3% | 100% | 98% | 50% | 20% | 7% | 0% | 0% | 1 | 919 |
| Engine without learned prior | 51.9% | 100% | 87% | 32% | 12% | 0% | 100% | 33% | 0 | 1,275 |
| Engine without decomposition | 68.8% | 100% | 100% | 97% | 92% | 93% | 0% | 0% | 2 | 722 |
| Engine without skills | **96.2%** | 100% | 100% | 97% | 92% | 85% | 100% | 100% | 3 | 313 |
| Full engine (with adopted skills) | 95.5% | 100% | 100% | 97% | 80% | 92% | 100% | 100% | 1 | 311 |

What this shows:

- The learned prior and the decomposition each carry real weight. Taking out the
  prior drops accuracy from 96% to 52%. Taking out decomposition drops it to 69%,
  and to 0% on the colour-split tasks.
- Skills did not raise overall accuracy. On a stream of random tasks, the
  validation gate correctly rejected every candidate skill set. On a stream with a
  recurring pattern it adopted 6 skills, which helped `motif4` (85% → 92%) but cost
  `flat4` (92% → 80%). The adoption gate measures the stream it learned from, not
  every future task mix.
- Wrong answers are rare: 0 to 3 per 420 tasks. Each is a program that fits every
  example and gives a wrong test answer, which no replay check can catch.

### ARC-AGI-1 public data (800 tasks, never trained on)

The engine without skills, with the same 2,000-step budget and one attempt per task:

| Split | Correct | Answered | Wrong answers |
| --- | --- | --- | --- |
| Training (400, the easier set) | 37 (9.25%) | 39 | 2 |
| Evaluation (400, the harder set) | **7 (1.75%)** | 7 | 0 |

For scale, the 2020 Kaggle winner (icecuber, a hand-built program-search
approach) scores 39% on the public evaluation set, and current frontier systems
report more than 90% on ARC-AGI-1. **This engine is not competitive on ARC.** Its
operation set is small and fixed, and most ARC tasks need object-level
reasoning it does not have. Its useful property is that it almost never answers
wrongly: it abstains instead.

The operation set was chosen by hand with ARC-style tasks in mind. The
evaluation split is the fairer of the two numbers.

## Limits

- **The generated-task scores measure the engine on its own language.** They
  show that search, the prior and decomposition work together. They do not
  measure general reasoning.
- The learned prior sees grids up to 12 × 12 and falls back to uniform above that.
- `APPROVED` means "fits every example and the consistent programs agree". It is
  not a guarantee that the test answer is right.
- The planner works on the facts and operators it is given. It cannot check
  that they describe the world correctly.
- One process lock serializes solver calls. Rate limits and the lock are per
  process.
- Memory tenancy is logical, not cryptographic, and tenants are not yet bound
  to API credentials. The API uses the fixed tenant `engine`.

## Files

| File | Purpose |
| --- | --- |
| `engine/ops.py` | Grid validation, operations, program runner |
| `engine/policy.py`, `engine/policy.npz` | Learned operation prior (NumPy inference, 2.6 MB weights) |
| `engine/train.py` | Retrains the prior (needs `requirements-neural.txt`) |
| `engine/tasks.py` | Task generator and held-out split |
| `engine/solver.py` | Search, decomposition, voting, oversight |
| `engine/skills.py` | Solution memory, skill mining, gated adoption |
| `engine/goals.py` | Goal planner |
| `engine/service.py` | Request validation and the shared solver used by the API |
| `engine/benchmark.py` | Benchmark and ablations |
| `tests/test_engine.py` | 38 tests covering all of the above and the API |

## Example

```bash
export RHNS_API_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
RHNS_REQUIRE_PERSISTENT_AUDIT=false RHNS_MEMORY_DB_PATH=./data/engine.db \
  uvicorn main:app --port 8090

curl -s -X POST localhost:8090/engine/plan \
  -H "Authorization: Bearer $RHNS_API_TOKEN" -H 'content-type: application/json' \
  -d '{"facts":["lead_received"],"goal":["proposal_drafted"],
       "operators":[
         {"id":"qualify","operation":"classify","target":"lead","needs":["lead_received"],"adds":["qualified"]},
         {"id":"price","operation":"calculate","target":"quote","needs":["qualified"],"adds":["priced"]},
         {"id":"draft","operation":"draft","target":"proposal","needs":["priced"],"adds":["proposal_drafted"]},
         {"id":"email","operation":"send_email","target":"customer","needs":["lead_received"],"adds":["proposal_drafted"],"cost":0.1}]}'
```

The planner returns qualify → price → draft and lists `email` under
`excluded_operators`, even though it is the cheapest route, because the policy
gate blocks sending email. With `RHNS_MEMORY_DB_PATH` set, a solved grid task
is answered from memory after a restart, in 0 search steps, after it has been
verified again.

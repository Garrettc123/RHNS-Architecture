# RHNS engine: program search, picture search and goal planning

`engine/` is the part of this repository that actually solves problems. It has two
solvers behind one oversight rule: an answer is returned only when an independent
check has replayed it, and nothing the engine produces is ever executed.

| Solver | Input | Output | Endpoint |
| --- | --- | --- | --- |
| Puzzle solver (`engine/solver.py`) | Grid examples (ARC format: 1–30 × 1–30, colours 0–9) | A program or rule that maps every example input to its output, and its answers for the test inputs | `POST /engine/solve` |
| Goal planner (`engine/goals.py`) | Facts, a goal, operators with preconditions and effects, constraints | An ordered plan that a simulator and the existing policy gate both accept, or a proof that none exists | `POST /engine/plan` |

Both endpoints sit in `main.py` behind the same controls as `/reason`: a bearer
token (503 until one is configured), the per-process rate limit, a 64 KiB body
limit and the hash-chained audit ledger. Each call writes one audit entry, and the
call fails with 503 if the chain does not verify before and after the write.

## How the puzzle solver works

It tries three ways of explaining the examples and stops at the first approved
answer: picture search, then program search, then learned rules. Whatever finds an
answer, the same oversight step decides whether it is returned.

### 1. Picture search

`engine/native/pieces.c` (the search) and `engine/pieces.py` (loading and replay).
The idea: the output is assembled from pictures that can be drawn from the input.

- **Draw.** 608 operations (cut into objects, pick one, fill, extend a line, sort,
  complete a symmetry, count, overlay, ...) are applied to all example inputs at
  once, cheapest first. Repeated results are dropped. Half a second yields tens of
  thousands of distinct pictures.
- **Explain.** A rule says where each output cell comes from: one picture as it is,
  a picture with its colours exchanged, up to four cases of the form "where picture
  A is filled, use picture B", or a table over two pictures. The search looks for
  the shortest rules that reproduce every example exactly.
- **Look again.** If it finds no rule, or only a long one, it spends the same budget
  once more, starting from the pictures that say most about the outputs.
- **Vote.** Every rule that fits votes. Each extra unit of length costs a third of a
  rule's weight. An answer loses most of its weight for each fact it breaks that
  holds in all examples, such as "nothing is ever erased" or "the output is
  symmetric".
- **Test itself.** Each example is hidden in turn and the rules are learned again
  from the others, as if it had never been there. Unless at least half of the hidden
  examples are predicted exactly, the answer is not approved.

The library has no dependencies and no trained weights. Without a build of it the
solver skips this method.

### 2. Program search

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

### 3. Learned rules

If neither search has an approved answer and no program fits, the solver tries to
learn the answer's structure directly from the examples. Each learner is accepted
only if it reproduces every example exactly, and every learner variant that fits
votes with equal weight.

- *Cell rules* (`engine/rules.py`): each output cell is looked up from facts about
  the input cell, such as its colour, its neighbours, whether it is enclosed, the
  first colour along each ray, its object's size, or its position. The learner tries
  feature sets from simplest to richest, including colour-relative ones. It also
  searches for the smallest set of up to three single facts that decides every cell.
  A table is kept only if it is consistent and has seen every test cell's evidence.
  If any test cell is new to it, there is no answer.
- *Two halves*: each output cell is decided by the matching cells of the input's two
  halves (logical AND, OR, XOR and similar).
- *Tiles and scaling* (`engine/tiles.py`): the output is scaled-up cells, fixed
  transforms of the input in each tile, or a self-similar copy.
- *Object picks* (`engine/objects.py`): the output is one object cut from the input,
  chosen by one rule (largest, smallest, odd colour out, ...) that picks exactly the
  output on every example.

### Verification and oversight

Every program that fits is replayed on all examples from the raw inputs. For picture
rules the replay (`run_pictures`) is a separate code path from the search: it redraws
only the pictures the rule names, one grid at a time. Consistent programs then vote
on the test answers, and `OversightAgent` gives the verdict:

- `APPROVED`: the winner reproduces every example, at least 60% of the vote agrees
  on the answer, and (for picture rules) the hidden-example test passed.
- `FLAGGED`: the winner reproduces every example, but consistent programs disagree or
  the hidden-example test failed.
- `BLOCKED`: nothing fits within budget, or the replay fails.

Only `APPROVED` answers are returned as answers. For a picture rule, `hidden_examples`
in the response says how many hidden examples were predicted, for example `[3, 4]`.

A request can set its compute: `budget` is the number of program-search steps (default
2,000, at most 5,000), and `pictures` is the picture-search budget in million cell
operations (default 100, at most 400, 0 to skip it).

### Memory and skills

Approved solutions are stored by a fingerprint of the examples and re-verified before
reuse. Picture rules and learned rules were chosen with particular test inputs in view,
so those solutions are reused for the same test inputs only. Programs found by program
search serve any.
Frequent 3–4 operation fragments are mined into skills, and a skill set is adopted
only if it strictly improves a separate validation set. Otherwise it is rolled back.
With `RHNS_MEMORY_DB_PATH` set, both persist in the repository's tenant-scoped SQLite
memory store.

### Building the picture search

```bash
python -m engine.pieces build   # needs any C compiler; takes a few seconds
```

The Docker image builds it in a separate stage, so the runtime image carries no
compiler. `RHNS_PIECES_LIB` points at a library elsewhere, and `RHNS_PIECES_MB`
sets its working memory (default 384 MB).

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

Each command reproduces the numbers in its section, on CPU.

### Held-out generated tasks (420 tasks)

```bash
python -m engine.benchmark --n 60 --budget 2000 --seed 424242
```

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
| Engine without learned prior | 52.1% | 100% | 88% | 32% | 12% | 0% | 100% | 33% | 0 | 1,275 |
| Engine without decomposition | 68.8% | 100% | 100% | 97% | 92% | 93% | 0% | 0% | 2 | 722 |
| Engine without learned rules | 96.2% | 100% | 100% | 97% | 92% | 85% | 100% | 100% | 3 | 313 |
| Engine without skills | **96.2%** | 100% | 100% | 97% | 92% | 85% | 100% | 100% | 3 | 313 |
| Engine with adopted skills | 95.5% | 100% | 100% | 97% | 80% | 92% | 100% | 100% | 1 | 311 |
| Full engine, picture search first | 94.5% | 100% | 100% | 95% | 93% | 83% | 90% | 100% | 12 | 259 |

All rows but the last leave the picture search out.

What this shows:

- The learned prior and the decomposition each carry real weight. Taking out the
  prior drops accuracy from 96% to 52%. Taking out decomposition drops it to 69%,
  and to 0% on the colour-split tasks.
- Skills did not raise overall accuracy. On a stream of random tasks, the
  validation gate correctly rejected every candidate skill set. On a stream with a
  recurring pattern it adopted 6 skills, which helped `motif4` (85% → 92%) but cost
  `flat4` (92% → 80%). The adoption gate measures the stream it learned from, not
  every future task mix.
- Wrong answers are rare without the picture search: 0 to 3 per 420 tasks. Each is a
  program that fits every example and gives a wrong test answer, which no replay check
  can catch.
- Trying the picture search first costs a little here: 94.5% instead of 96.2%, and 12
  wrong answers instead of 3. These tasks are written in program search's own language.
  On real puzzles the order pays off many times over (below).
- The learned rules change nothing here. Every generated task is a program of
  the engine's own operations, which search already finds. The rules are for
  tasks that aren't.

### ARC-AGI public puzzles

```bash
python -m engine.benchmark --n 0 --arc ARC-AGI/data --arc2 ARC-AGI-2/data \
  --split evaluation                            # standard setting
python -m engine.benchmark --n 0 --arc ARC-AGI/data --arc2 ARC-AGI-2/data \
  --split evaluation --deep --pictures 1000     # deep setting
```

**How this was tested.** The picture search was developed on four public sets: the
ARC-AGI-1 training set (400), ConceptARC (160), MiniARC (149) and the 233 puzzles of
the ARC-AGI-2 training set that are not in ARC-AGI-1. The design was then frozen and the
two evaluation sets were scored. No puzzle in either was looked at to choose an
operation or a setting.

They were scored a second time after a code review. It found an operation that never ran
("overlay, centred"), a hidden-example test that could see the size and colours of the
hidden output, and memory bugs on very large requests. The tables show the fixed version.
The first scores were 142 and 165 of 400 at the two settings below; the fixed version
gets 141 and 165. The ARC-AGI-1 evaluation set had also been scored for the two earlier
versions of the engine (7 and 32 of 400).

One more fix came after that. The search still chose which operations to try with the
hidden output's size in view. On small random puzzles built to expose this, 43 of 1,200
hidden examples came out differently than when the example is really removed, 42 of them
in the engine's favour. Now all 1,200 come out the same. In the ARC sets it changed
nothing: on all 400 ARC-AGI-1 evaluation puzzles the rules, answers and approvals at the
standard setting are identical, and so are those of every puzzle the fix could affect at
the deep setting and in the other sets.

One of the 400 shares an example with a training puzzle. Six ARC-AGI-2 evaluation puzzles
are also in the ARC-AGI-1 evaluation set.

One limit on "unseen": the operations were written by an AI model (Claude) whose own
training data may include public ARC puzzles. Only a private test set would rule that
out.

**Evaluation sets:**

| Set | Setting | Best guess right | One of two right | Approved | Approved and right | Median time |
| --- | --- | --- | --- | --- | --- | --- |
| ARC-AGI-1 evaluation (400) | standard | 141 (35.3%) | 150 (37.5%) | 137 | 125 (91%) | 1.6 s |
| ARC-AGI-1 evaluation (400) | deep | **165 (41.3%)** | **177 (44.3%)** | 163 | 147 (90%) | 10 s |
| ARC-AGI-2 evaluation (120) | standard | 3 (2.5%) | 3 (2.5%) | 3 | 2 | 1.8 s |

The deep setting searches ten times as long, with four times the limits. It was not run
on ARC-AGI-2. With 400 puzzles, 41.3% carries a 95% interval of about 36% to 46%. Two of
the three ARC-AGI-2 puzzles it solves are among the six shared with ARC-AGI-1. Times are
for one CPU core. The standard setting uses about 170 MB of memory, the deep one about
1 GB, and its slowest puzzle took 77 seconds.

The verdicts hold up on unseen puzzles. At the standard setting 125 of 137 approved
answers are right (91%), against 16 of the 54 it flagged (30%). On the other 209 puzzles
it found no rule and said so.

**Development sets** (used to build it, so these numbers flatter it), standard setting:

| Set | Best guess right | One of two right | Approved | Approved and right | Median time |
| --- | --- | --- | --- | --- | --- |
| ARC-AGI-1 training (400) | 250 (62.5%) | 269 (67.3%) | 238 | 226 (95%) | 1.0 s |
| ConceptARC (160) | 46 (28.8%) | 64 (40.0%) | 59 | 35 (59%) | 1.0 s |
| MiniARC (149) | 98 (65.8%) | 102 (68.5%) | 84 | 80 (95%) | 1.1 s |

"Best guess" counts the top answer whether or not it was approved. "One of two" counts
a puzzle as solved if either of its best two answers is right; ARC Prize also allows two
attempts. A puzzle counts only when every one of its test outputs is right.

**What each method adds** on the ARC-AGI-1 evaluation set (400, best guess, standard
setting):

| Methods | Right | Approved answers that were wrong |
| --- | --- | --- |
| Program search alone | 7 | |
| and learned rules (the previous version) | 32 | 2 of 34 |
| and picture search | **141** | 12 of 137 |

**For scale.** Published scores on the same public evaluation set, for solvers that search
for a rule or learn from the puzzle at hand alone:

| System | Score | Compute |
| --- | --- | --- |
| **This engine, deep** | 41.3% with one answer, 44.3% with two | 10 s per puzzle on one CPU core |
| [icecuber](https://arcprize.org/blog/introducing-arc-agi-public-leaderboard), rule search, winner of the 2020 Kaggle contest | 39% | its run exceeded ARC Prize's 12-hour limit |
| **This engine, standard** | 35.3% with one, 37.5% with two | 1.6 s per puzzle on one CPU core |
| [FairlySymbolic](https://arxiv.org/abs/2611.13831), evolutionary rule search (2026) | 25.8% with one, 27.5% with two | 3,840 s per puzzle |
| [CompressARC](https://arxiv.org/abs/2512.06104), a small network trained on each puzzle alone (2025) | 20% with two | about 20 minutes per puzzle on a desktop GPU |
| [F3-AGI v4.0](https://arxiv.org/abs/2611.13325), rule search (2026) | 14.0% with one, 14.3% with two | 1.6 s per puzzle |

We found no higher published score on this set for a solver that searches for rules
instead of using a trained model. That describes what we found, not a verified record.
Program search here does contain a small trained network, but none of these puzzles was
solved by program search: the picture search found 139 of the 141 (163 of the 165), the
learned rules the other two, and neither has trained weights. Networks trained on
ARC puzzles do a little better: [TRM](https://arxiv.org/abs/2510.04871), with 7 million
parameters, reports 45%. Frontier AI models score
[above 90%](https://arxiv.org/abs/2603.13372) on ARC-AGI-1, so this engine is far from the
best overall.

Public scores deserve care. ARC Prize measured icecuber at 17% on its semi-private set,
against 39% on the public one. This engine has not been scored on a private set, and the
scores here are self-reported.

## Limits

- **The generated-task scores measure the engine on its own language.** They
  show that search, the prior and decomposition work together. They do not
  measure general reasoning.
- A picture rule can only use pictures its 608 operations can draw and rules of at
  most four cases. Puzzles that need counting into the output, several steps that
  depend on each other, or a new idea of what an object is are mostly out of reach.
- A learned rule is a lookup table. It can only answer when every test cell's
  evidence was seen in the examples, so it says nothing about inputs unlike them.
- The learned prior sees grids up to 12 × 12 and falls back to uniform above that.
- `APPROVED` means "fits every example and the consistent programs agree". For a
  picture rule it also means that the search passed its own hidden-example test.
  Program search and learned rules have no such test. It is never a guarantee that the
  answer is right.
- The picture search handles at most 16 grids per request (examples plus test inputs)
  and runs one request at a time per process.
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
| `engine/solver.py` | The order of methods, program search, decomposition, voting, oversight |
| `engine/native/pieces.c` | Picture search core (C, no dependencies) |
| `engine/pieces.py` | Builds and loads the core; replays and describes picture rules |
| `engine/rules.py` | Cell rules (feature tables, colour-relative rules, smallest sufficient evidence) and two-halves rules |
| `engine/objects.py` | Object picks |
| `engine/tiles.py` | Scaled cells, tiles and self-similar outputs |
| `engine/skills.py` | Solution memory, skill mining, gated adoption |
| `engine/goals.py` | Goal planner |
| `engine/service.py` | Request validation and the shared solver used by the API |
| `engine/benchmark.py` | Benchmark and ablations |
| `tests/test_engine.py` | Program search, learned rules, planner, skills and the API |
| `tests/test_pieces.py`, `tests/fuzz_pieces.c` | Picture search: solving, independent replay, limits, fallback, and random input under memory checks |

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

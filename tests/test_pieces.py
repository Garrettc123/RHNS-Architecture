"""Picture search: building the C core, solving, independent replay, limits and fallback."""
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import main
from audit.ledger import AuditLedger
from engine import pieces, service
from engine.ops import program_size, run_program, to_grid
from engine.policy import UniformPolicy
from engine.skills import SkillLibrary
from engine.solver import OversightAgent, Ruling, Solver, TaskEnvelope, verify

TOKEN = "0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(scope="module")
def core(tmp_path_factory):
    """Compile the C source for these tests, so they never run against a stale build."""
    if not any(map(shutil.which, ("cc", "gcc", "clang"))):
        pytest.skip("no C compiler on this machine")
    path = pieces.build(tmp_path_factory.mktemp("pieces") / "libpieces.so")
    patch = pytest.MonkeyPatch()
    patch.setenv("RHNS_PIECES_LIB", str(path))
    assert pieces.reload()
    yield pieces
    patch.undo()
    pieces.reload()


def rows(*text):
    """'.' is blank, a digit is a colour."""
    return to_grid([[0 if c == "." else int(c) for c in row] for row in text])


def solve(train, *queries, **limits):
    solver = Solver(UniformPolicy(), split=False, rules=False)
    return solver.solve(TaskEnvelope(tuple(train), tuple(queries), budget=1, **limits))


# Three small puzzles written for this file. None is a single operation of the
# Python search, and each needs a different part of the picture search.

MARK_LARGEST = (  # recolour the largest shape 2, leave the others alone
    [(rows("33...", "33..3", "3....", "....3", "...33"), rows("22...", "22..3", "2....", "....3", "...33")),
     (rows(".4...", ".4.44", "...44", "4..44", "4...."), rows(".4...", ".4.22", "...22", "4..22", "4....")),
     (rows("6....", "...66", "66.66", "66...", "66..."), rows("6....", "...66", "22.66", "22...", "22..."))],
    rows("5..55", "...55", ".5.55", "...5.", "5...."), rows("5..22", "...22", ".5.22", "...2.", "5...."))

KEEP_BOTH = (  # a wall splits the grid: keep the cells filled on both sides, in colour 8
    [(rows("1.1511.", ".1.5.1.", "11.51.1"), rows("8..", ".8.", "8..")),
     (rows("..151.1", "1115.11", ".1.5.1."), rows("..8", ".88", ".8.")),
     (rows("1..51..", ".1.51.1", "..15..1"), rows("8..", "...", "..8"))],
    rows("11.5.11", "..15..1", "1115.1."), rows(".8.", "..8", ".8."))

JOIN_PAIRS = (  # join two cells of one colour that share a row, leave the rest
    [(rows("......", ".3..3.", "......", "2....."), rows("......", ".3333.", "......", "2.....")),
     (rows("4....4", "......", "..7...", "......"), rows("444444", "......", "..7...", "......")),
     (rows("......", "6.6...", "......", "...8.8"), rows("......", "666...", "......", "...888"))],
    rows(".9...9", "......", ".1.1..", "....2."), rows(".99999", "......", ".111..", "....2."))


@pytest.mark.parametrize("train, query, answer", [MARK_LARGEST, KEEP_BOTH, JOIN_PAIRS])
def test_picture_search_solves_and_every_answer_is_replayed(core, train, query, answer):
    result = solve(train, query)
    assert result.verdict == "APPROVED", result.reason
    assert result.program[0] == "pictures"
    assert result.outputs == [answer.tolist()]
    assert verify(result.program, train)
    assert np.array_equal(run_program(result.program, query), answer)
    assert [c.method for c in result.trace.children] == ["pictures"]  # approved, so nothing else was tried
    assert result.hidden_examples[0] * 2 >= result.hidden_examples[1] > 0
    assert program_size(result.program) >= 1
    assert core.describe(result.program[2])
    json.dumps(result.to_dict())


def test_an_answer_the_search_cannot_reproduce_itself_is_not_approved(core):
    train, query, answer = MARK_LARGEST
    env = TaskEnvelope(tuple(train), (query,))
    program = solve(train, query).program
    judge = OversightAgent().judge
    assert judge(env, program, 0.99, (2, 3))[0] == judge(env, program, 0.99, (2, 4))[0] == "APPROVED"
    assert judge(env, program, 0.99, (1, 3))[0] == "FLAGGED"  # predicted too few hidden examples
    assert judge(env, program, 0.99, (0, 0))[0] == "FLAGGED"  # one example: nothing could be hidden
    lone = solve(train[:1], query)
    assert lone.verdict == "FLAGGED" and lone.outputs is None and "one example" in lone.reason


def test_methods_take_turns_and_the_best_verdict_wins(core):
    train, query, answer = MARK_LARGEST

    def ruling(verdict, value):
        guesses = [] if verdict == "BLOCKED" else [[rows(value)]]
        return Ruling(verdict, verdict.lower(), ["seq", []], guesses, 0.5, [], 0.0, 1, None)
    flagged, approved, blocked = ruling("FLAGGED", "1"), ruling("APPROVED", "2"), ruling("BLOCKED", "3")
    won = flagged.or_else(approved)
    assert won is approved and [g[0].tolist() for g in won.guesses] == [[[2]], [[1]]]
    assert ruling("FLAGGED", "1").or_else(ruling("FLAGGED", "4")).guesses[0][0].tolist() == [[1]]
    assert blocked.or_else(ruling("BLOCKED", "5")).reason == "blocked"
    assert [len(blocked.or_else(ruling("FLAGGED", "6")).guesses)] == [1]


def test_rules_never_miss_an_example_on_tiny_grids(core):
    """Regression: a set of cells whose hash was 0 matched an empty cache slot, so on
    grids this small one puzzle in seven got a rule that did not fit its examples."""
    for seed in range(60):
        rng, pairs = random.Random(seed), []
        turn, base = rng.choice(["mirror", "flip", "transpose", "half turn"]), rng.choice(["mirror", "flip", "roll up", "roll left"])
        colour = rng.randint(1, 3)
        for _ in range(3):
            g = to_grid([[rng.randint(0, 3) for _ in range(2)] for _ in range(2)])
            x, y = core.render([turn], g), core.render([base], g)
            if x is not None and y is not None:
                pairs.append((g, to_grid(np.where(g == colour, x, np.where(x == 0, 4, y)).tolist())))
        if pairs:
            for a in core.search(pairs, [pairs[0][0]], budget=4)["answers"]:
                assert verify(["pictures", [], {"canvas": True, "rule": a["rule"]}], pairs)


def test_a_changed_program_no_longer_passes_the_independent_check(core):
    train, query, _ = KEEP_BOTH
    program = json.loads(json.dumps(solve(train, query).program))
    assert verify(program, train)
    rule = program[2]["rule"]
    if rule["kind"] == "cases":
        rule["else"], rule["cases"] = {"colour": 3}, []
    else:
        rule["table"][-1][-1] = 3
    assert not verify(program, train)


def test_replay_agrees_with_the_search_on_random_tasks(core):
    """The search and the replay are separate code paths and must never disagree."""
    rng = random.Random(5)
    names = [n for n in core.operations() if not n.startswith("window")]
    checked = 0
    for _ in range(40):
        size = rng.randint(3, 9)
        grids = [to_grid([[rng.choice((0, 0, 0, 1, 2, 5)) for _ in range(size)] for _ in range(size)]) for _ in range(4)]
        path = rng.sample(names, 2)
        outs = [core.render(path, g) for g in grids]
        if any(o is None for o in outs):
            continue
        pairs = list(zip(grids[:3], outs[:3]))
        found = core.search(pairs, grids[3:], budget=10)
        for answer in found["answers"]:
            program = ["pictures", [], {"canvas": all(a.shape == b.shape for a, b in pairs), "rule": answer["rule"]}]
            assert verify(program, pairs)
            assert run_program(program, grids[3]).tolist() == answer["grids"][0]
            checked += 1
    assert checked >= 10


def test_hostile_or_impossible_requests_are_refused_quietly(core):
    g = rows("12", "3.")
    assert core.render(["no such operation"], g) is None
    assert core.render(["crop\ncrop"], g) is None
    assert core.render(["crop"] * 25, g) is None
    assert core.render([], g).tolist() == g.tolist()
    assert core.search([], [g]) is None
    assert core.search([(g, g)] * 16, [g]) is None  # more grids than one call takes
    for bad in (np.zeros((31, 30), np.int8), np.zeros((0, 3), np.int8), np.full((2, 2), 10), np.full((2, 2), -1),
                np.zeros(4, np.int8), np.zeros((2, 2))):
        with pytest.raises(ValueError):
            core.render([], bad)
        with pytest.raises(ValueError):
            core.search([(g, bad)], [g])
    unknown = {"canvas": True, "rule": {"kind": "map", "of": [{"picture": []}], "table": [[0, 0], [1, 1], [2, 2]]}}
    assert core.run_pictures(unknown, g) is None  # colour 3 is not in the table
    lone = {"canvas": False, "rule": {"kind": "cases", "cases": [], "else": {"colour": 4}}}
    assert core.run_pictures(lone, g) is None  # one colour says nothing about the size


def test_biggest_allowed_request_stays_within_its_limits(core):
    rng = random.Random(1)
    noise = [to_grid([[rng.randrange(10) for _ in range(30)] for _ in range(30)]) for _ in range(23)]
    found = core.search(list(zip(noise[:10], noise[10:20])), noise[20:23], budget=20)
    assert found["answers"] == []  # noise has no rule, and the search says so
    flat = [to_grid([[rng.randrange(3)] * 30] * 30) for _ in range(16)]
    found = core.search([(g, g) for g in flat[:15]], flat[15:], budget=5)  # as many cells as one call can hold
    assert found["answers"][0]["grids"] == [flat[15].tolist()]


@pytest.mark.parametrize("path, inputs", [
    # Two colours in every visible input: "twice as large" and "as many times as there
    # are colours" both fit, and only one is right for the hidden example.
    (["enlarge by colours"], [("12", "1."), ("3.", "44"), ("12", "3.")]),
    # Two outputs are one row of two cells. With the third hidden, "the last two cells" fits too.
    (["bottom half"], [("..", "22", "22"), ("....", ".1.3", ".1.."), ("11", "31")]),
])
def test_a_hidden_example_is_hidden_completely(core, path, inputs):
    """Not even the size of a hidden output may help: the count must be what you get
    when the search never receives the example."""
    train = [(g, core.render(path, g)) for g in (rows(*text) for text in inputs)]
    assert len({b.shape for _, b in train}) == 2
    hits = 0
    for k in range(3):
        answers = core.search(train[:k] + train[k + 1:], [train[k][0]], budget=20)["answers"]
        hits += bool(answers) and answers[0]["grids"][0] == train[k][1].tolist()
    assert core.search(train, [train[0][0]], budget=20, check=True)["hidden"][:2] == [hits, 3]


def test_core_survives_random_input_under_memory_checks(tmp_path):
    """The core reads untrusted grids, so run it under the address and undefined-behaviour
    sanitizers. Their build also leaves a guarded gap behind every allocation."""
    cc, flags = shutil.which("gcc") or shutil.which("clang"), ["-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
    (tmp_path / "probe.c").write_text("int main(void) { return 0; }")
    probe = str(tmp_path / "probe")
    if not cc or subprocess.run([cc, *flags, probe + ".c", "-o", probe], capture_output=True).returncode \
            or subprocess.run([probe], capture_output=True).returncode:
        pytest.skip("no working compiler with sanitizers on this machine")
    source = Path(__file__).with_name("fuzz_pieces.c")
    subprocess.run([cc, *flags, str(source), "-lm", "-o", str(tmp_path / "fuzz")], check=True)
    for seed, tasks, megabytes in ((1, 100, 192), (2, 40, 32)):  # the second run has too little memory on purpose
        done = subprocess.run([str(tmp_path / "fuzz"), str(seed), str(tasks), "3", str(megabytes)],
                              capture_output=True, text=True, timeout=600)
        assert done.returncode == 0, done.stderr[-3000:]


def test_picture_solution_is_remembered_with_its_evidence_for_the_same_query_only(core):
    train, query, answer = JOIN_PAIRS
    solver = Solver(UniformPolicy(), SkillLibrary(), split=False, rules=False)

    def ask(q):
        return solver.solve(TaskEnvelope(tuple(train), (q,), budget=1))
    first, again = ask(query), ask(query)
    assert first.verdict == again.verdict == "APPROVED"
    assert [c.method for c in again.trace.children] == ["memory"] and again.picture_budget == 0 < first.picture_budget
    assert again.outputs == [answer.tolist()] and again.agreement == pytest.approx(first.agreement, abs=1e-3)
    assert (again.hidden_examples, again.consistent_programs) == (first.hidden_examples, first.consistent_programs)
    other = rows("7..7..", "......", "......", ".2..2.")
    fresh = ask(other)  # votes were counted on the first query, so a new one is solved afresh
    assert [c.method for c in fresh.trace.children] == ["pictures"]
    assert fresh.outputs == [rows("7777..", "......", "......", ".2222.").tolist()]
    assert [c.method for c in ask(other).trace.children] == ["memory"]


def test_picture_solution_stored_without_a_query_is_not_used_for_one(core):
    train = ((rows("12", "12"), rows("21", "21")), (rows("3.", "3."), rows(".3", ".3")))
    query = rows("12.", "..3", "4..")  # mirror it, or swap its first two columns? Nobody voted on that yet
    solver = Solver(UniformPolicy(), SkillLibrary(), split=False, rules=False)
    assert solver.solve(TaskEnvelope(train, (), budget=1)).verdict == "APPROVED"
    asked = solver.solve(TaskEnvelope(train, (query,), budget=1))
    fresh = Solver(UniformPolicy(), SkillLibrary(), split=False, rules=False).solve(TaskEnvelope(train, (query,), budget=1))
    assert (asked.verdict, asked.agreement) == (fresh.verdict, fresh.agreement) and fresh.verdict == "FLAGGED"


def test_stored_program_that_cannot_answer_a_new_query_is_replaced():
    train = ((rows("12"), rows("1.")),)
    library, env = SkillLibrary(), TaskEnvelope(train, (rows("22"),), budget=500)
    library.record(env.fingerprint(), ["seq", ["keep_1"]], [(["seq", ["keep_1"]], 1.0)])
    assert run_program(["seq", ["keep_1"]], rows("22")) is None  # no colour 1 to keep
    solver = Solver(UniformPolicy(), library, split=False, rules=False, pictures=False)
    first, again = solver.solve(env), solver.solve(env)
    assert [c.method for c in first.trace.children] == ["search"] and first.program != ["seq", ["keep_1"]]
    if first.verdict == "APPROVED":
        assert [c.method for c in again.trace.children] == ["memory"] and again.outputs == first.outputs


def test_low_memory_means_fewer_answers_and_never_a_crash(core, tmp_path):
    """A full work area once crashed the process on an ordinary large request."""
    script = tmp_path / "low.py"
    script.write_text(
        "import random, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from engine import pieces\n"
        "from engine.ops import to_grid\n"
        "rng = random.Random(3)\n"
        "for n in (3, 10, 15):\n"
        "    g = [to_grid([[rng.choice((0, 0, 0, 1, 2)) for _ in range(30)] for _ in range(30)]) for _ in range(n + 1)]\n"
        "    found = pieces.search([(x, pieces.render(['mirror'], x)) for x in g[:n]], g[n:], budget=100, check=n == 3)\n"
        "    assert found is not None\n"
        "print('alive')\n")
    env = {**os.environ, "RHNS_PIECES_MB": "64"}
    done = subprocess.run([sys.executable, str(script), str(Path(__file__).resolve().parents[1])], env=env,
                          capture_output=True, text=True, timeout=600)
    assert done.stdout.strip() == "alive", (done.returncode, done.stderr[-2000:])


def test_without_the_library_the_solver_still_works(monkeypatch, tmp_path):
    monkeypatch.setenv("RHNS_PIECES_LIB", str(tmp_path / "missing.so"))
    try:
        assert not pieces.reload() and pieces.operations() == [] and pieces.render([], rows("1")) is None
        train, query, _ = MARK_LARGEST
        assert solve(train, query).verdict == "BLOCKED"  # says it has no answer instead of failing
        broken = tmp_path / "missing.so"
        broken.write_bytes(b"not a library")
        assert not pieces.reload()
    finally:
        monkeypatch.undo()
        pieces.reload()


def test_api_answers_with_a_picture_rule_and_audits_it(core, monkeypatch):
    monkeypatch.setenv("RHNS_API_TOKEN", TOKEN)
    monkeypatch.setenv("RHNS_REQUIRE_PERSISTENT_AUDIT", "false")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("RHNS_MEMORY_DB_PATH", raising=False)
    monkeypatch.setattr(main, "ledger", AuditLedger())
    monkeypatch.setattr(service, "_solver", None)
    main.rate_limiter.reset()
    train, query, answer = MARK_LARGEST
    body = {"train": [{"input": a.tolist(), "output": b.tolist()} for a, b in train], "test": [query.tolist()], "budget": 50}
    reply = TestClient(main.app).post("/engine/solve", headers=AUTH, json=body)
    main.rate_limiter.reset()
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert result["verdict"] == "APPROVED" and result["outputs"] == [answer.tolist()]
    assert result["program"][0] == "pictures" and result["audit"]["chain_valid"] is True
    assert "guesses" not in result  # answers that were not approved stay inside
    assert main.ledger.entries[-1].payload["program_sha256"] == result["program_sha256"]


def test_request_can_limit_or_skip_the_picture_search(core, monkeypatch):
    monkeypatch.setattr(service, "_solver", Solver(UniformPolicy(), split=False, rules=False))
    train, query, answer = MARK_LARGEST
    body = {"train": [{"input": a.tolist(), "output": b.tolist()} for a, b in train], "test": [query.tolist()], "budget": 20}
    assert service.solve(body)["picture_budget"] == service.DEFAULT_PICTURES
    small = service.solve({**body, "pictures": 40})
    assert small["picture_budget"] == 40 and small["outputs"] == [answer.tolist()]
    skipped = service.solve({**body, "pictures": 0})
    assert skipped["picture_budget"] == 0 and skipped["verdict"] == "BLOCKED"
    for bad in (-1, service.MAX_PICTURES + 1, 1.5, True, "9"):
        with pytest.raises(ValueError):
            service.parse_solve({**body, "pictures": bad})

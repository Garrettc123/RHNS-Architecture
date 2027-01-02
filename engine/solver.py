"""Recursive solver: recall -> picture search -> program search and sub-goals -> learned rules -> verify.

Search is best-first on -log p(program) under the operator prior (Levin tree
search). Cost is counted in ``steps``: one step executes one op on every
training pair. A program is accepted only if a fresh interpreter run reproduces
every training output exactly. That proves consistency with the examples; it
does not prove the program is the intended rule, so disagreement between
consistent programs lowers ``agreement`` and can block the answer.
"""
from __future__ import annotations

import hashlib
import heapq
import itertools
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from engine import pieces
from engine.ops import OP_NAMES, Grid, apply_op, layer, program_size, run_program
from engine.policy import default_policy
from engine.objects import pick_induce
from engine.rules import atom_induce, halves_induce, induce, rel_induce
from engine.skills import SkillLibrary
from engine.tiles import tiles_induce


@dataclass(frozen=True)
class TaskEnvelope:
    """One request: example pairs, query inputs and hard limits on compute."""
    train: Tuple[Tuple[Grid, Grid], ...]
    queries: Tuple[Grid, ...] = ()
    budget: int = 2000  # program search: operations tried on every example
    pictures: int = 100  # picture search: million cell operations, about 0.5 s
    max_depth: int = 5
    min_agreement: float = 0.6

    def fingerprint(self, queries: bool = False) -> str:
        """Identity of the examples, or of the examples and the queries together."""
        h = hashlib.sha256()
        for g in (g for pair in self.train for g in pair):
            h.update(repr(g.shape).encode() + g.tobytes())
        if queries:
            h.update(b"queries")  # so this key never equals one of examples alone, even without queries
            for g in self.queries:
                h.update(repr(g.shape).encode() + g.tobytes())
        return h.hexdigest()


@dataclass
class NodeTrace:
    """One node of the recursive goal tree."""
    goal: str
    method: str
    solved: bool = False
    steps: int = 0
    children: List["NodeTrace"] = field(default_factory=list)


@dataclass
class Result:
    verdict: str  # APPROVED | FLAGGED | BLOCKED
    reason: str
    program: Optional[list]
    outputs: Optional[List[List[List[int]]]]
    agreement: float
    steps: int
    budget: int
    consistent_programs: int
    trace: NodeTrace
    hidden_examples: Optional[Tuple[int, int]] = None  # (predicted, tried) with each example hidden in turn
    picture_budget: int = 0  # million cell operations the picture search was allowed; 0 if it did not run
    guesses: List[List[Grid]] = field(default_factory=list)  # every distinct answer, best first; for benchmarks only

    def to_dict(self) -> Dict[str, Any]:
        """The API response. Guesses that were not approved stay out of it."""
        return {k: v for k, v in asdict(self).items() if k != "guesses"}


@dataclass
class Ruling:
    """One way of explaining the examples, with oversight's verdict on it."""
    verdict: str
    reason: str
    program: Optional[list]
    guesses: List[List[Grid]]
    agreement: float
    programs: List[Tuple[list, float]]
    rest: float
    fitting: int
    hidden: Optional[Tuple[int, int]]

    def or_else(self, other: "Ruling") -> "Ruling":
        """This ruling, unless a later method's has a better verdict. The loser's
        different answers stay on as second choices."""
        rank = ("BLOCKED", "FLAGGED", "APPROVED").index
        keep = self.verdict != "BLOCKED" and rank(self.verdict) >= rank(other.verdict)
        first, second = (self, other) if keep else (other, self)
        first.guesses = first.guesses + [g for g in second.guesses if not any(_same(g, k) for k in first.guesses)]
        return first


def _nothing() -> Ruling:
    return Ruling("BLOCKED", "nothing tried", None, [], 0.0, [], 0.0, 0, None)


def verify(program: list, pairs: Sequence[Tuple[Grid, Grid]]) -> bool:
    """Independent check: re-run from the raw inputs, sharing no search state."""
    for a, b in pairs:
        out = run_program(program, a)
        if out is None or not np.array_equal(out, b):
            return False
    return True


def _same(a: Sequence[Grid], b: Sequence[Grid]) -> bool:
    return len(a) == len(b) and all(np.array_equal(x, y) for x, y in zip(a, b))


class OversightAgent:
    """Single writer of the final verdict."""

    def judge(self, env: TaskEnvelope, program: Optional[list], agreement: float,
              hidden: Optional[Tuple[int, int]] = None) -> Tuple[str, str]:
        """``hidden``: (predicted, tried) when each example in turn was hidden from the learner."""
        if program is None:
            return "BLOCKED", "no program consistent with the examples within budget"
        if not verify(program, env.train):
            return "BLOCKED", "independent verification failed"
        if agreement < env.min_agreement:
            return "FLAGGED", "consistent programs disagree on the query"
        if hidden is not None and hidden[1] == 0:
            return "FLAGGED", "one example is too few to test the search by hiding it"
        if hidden is not None and 2 * hidden[0] < hidden[1]:
            return "FLAGGED", f"the same search predicted only {hidden[0]} of {hidden[1]} examples hidden from it"
        return "APPROVED", "reproduces every example; consistent programs agree on the query"


class Solver:
    EXTRA = 0.5  # share of spent steps reused to look for rival programs
    MAX_SOLUTIONS = 6

    def __init__(self, policy=None, skills: Optional[SkillLibrary] = None, split: bool = True,
                 rules: bool = True, pictures: bool = True):
        self.policy = policy or default_policy()
        self.skills = skills
        self.split = split
        self.rules = rules
        self.pictures = pictures
        self.oversight = OversightAgent()

    # -- direct search -----------------------------------------------------
    def _search(self, pairs, budget: int, max_depth: int, keep_going: bool, care=None):
        """Return ([(ops, -log p)], steps).

        ``care`` optionally marks, per pair, the target cells that must match;
        the rest are hidden in the final answer and may hold anything.
        """
        target = [b for _, b in pairs]
        goal = [(b.shape, b.tobytes()) for b in target]

        def reached(states) -> bool:
            if care is None:
                return [(g.shape, g.tobytes()) for g in states] == goal
            return all(g.shape == b.shape and np.array_equal(g[m], b[m])
                       for g, b, m in zip(states, target, care))
        macros = self.skills.macros() if self.skills else []
        tie, heap, seen = itertools.count(), [], set()
        found: List[Tuple[tuple, float]] = []
        steps, limit = 0, budget

        def push(states, ops, cost):
            if len(ops) >= max_depth:
                return
            idx, logp = self.policy.log_probs(states, target)
            scale = math.log(1 - self.skills.mass) if macros else 0.0
            for i, lp in zip(idx.tolist(), logp.tolist()):
                heapq.heappush(heap, (cost - lp - scale, next(tie), states, ops, (OP_NAMES[i],)))
            for macro, lp in macros:
                if len(ops) + len(macro) <= max_depth:
                    heapq.heappush(heap, (cost - lp, next(tie), states, ops, macro))

        start = [a for a, _ in pairs]
        seen.add(tuple((g.shape, g.tobytes()) for g in start))
        if reached(start):
            return [((), 0.0)], 0
        push(start, (), 0.0)
        while heap and steps < limit and len(found) < self.MAX_SOLUTIONS:
            cost, _, states, ops, move = heapq.heappop(heap)
            for name in move:
                if steps >= limit:
                    break
                steps += 1
                states = [apply_op(name, g) for g in states]
                if any(g is None for g in states):
                    break
            else:
                ops = ops + move
                key = tuple((g.shape, g.tobytes()) for g in states)
                if reached(states):
                    found.append((ops, cost))
                    if not keep_going:
                        break
                    if len(found) == 1:
                        limit = min(budget, steps + max(50, int(steps * self.EXTRA)))
                elif key not in seen:
                    seen.add(key)
                    push(states, ops, cost)
        return found, steps

    # -- recursion ---------------------------------------------------------
    def _split(self, pairs, budget: int, max_depth: int, trace: NodeTrace):
        """Solve each colour layer as its own sub-goal, then overlay.

        Layers are overlaid lowest colour first, so a layer's cells under a
        lower colour are hidden in the answer: they are not part of its goal.
        """
        colors = sorted({c for a, _ in pairs for c in np.unique(a).tolist()} - {0})
        out_colors = {c for _, b in pairs for c in np.unique(b).tolist()} - {0}
        if not 2 <= len(colors) <= 5 or not out_colors <= set(colors):
            return None, 0
        node, used, parts = NodeTrace("recover each colour layer", "split"), 0, {}
        trace.children.append(node)
        for k, c in enumerate(colors):
            sub = [(layer(a, c), layer(b, c)) for a, b in pairs]
            care = [~np.isin(b, colors[:k]) for _, b in pairs]
            share = (budget - used) // (len(colors) - len(parts))
            found, steps = self._search(sub, share, max_depth, keep_going=False, care=care)
            used += steps
            node.children.append(NodeTrace(f"colour {c}", "search", bool(found), steps))
            if not found:
                node.steps = used
                return None, used
            parts[str(c)] = ["seq", list(found[0][0])]
        program = ["split", [], parts]
        node.steps, node.solved = used, verify(program, pairs)
        return (program if node.solved else None), used

    def _program(self, pairs, env: TaskEnvelope, trace: NodeTrace):
        """Metacognitive schedule: a quick direct pass, then decomposition, then
        the rest of the budget on a deeper direct pass."""
        programs: List[Tuple[list, float]] = []
        steps = 0
        schedule = [("search", 0.25), ("split", 0.35), ("search", 1.0)] if self.split else [("search", 1.0)]
        for method, share in schedule:
            allowance = min(env.budget - steps, int(env.budget * share))
            if allowance <= 0:
                continue  # skip this pass; total budget may remain for later shares
            if method == "search":
                found, used = self._search(pairs, allowance, env.max_depth, keep_going=True)
                programs = [(["seq", list(ops)], cost) for ops, cost in found]
                trace.children.append(NodeTrace("direct program", "search", bool(found), used))
            else:
                program, used = self._split(pairs, allowance, env.max_depth, trace)
                programs = [(program, float(program_size(program)))] if program else []
            steps += used
            if programs:
                break
        return programs, steps

    def _learn(self, pairs, env: TaskEnvelope, trace: NodeTrace) -> List[Tuple[list, float]]:
        """Learn each output cell from local evidence. Answers less often, and is rarely wrong."""
        q = list(env.queries)
        found = (induce(pairs, q) or rel_induce(pairs, q) or atom_induce(pairs, q)
                 or halves_induce(pairs, q) or tiles_induce(pairs, q) or pick_induce(pairs, q))
        trace.children.append(NodeTrace("learn a cell rule", "rules", bool(found), 0))
        return [(program, 0.0) for program, _ in found]

    def _rule_on(self, env: TaskEnvelope, programs, rest: float = 0.0, fitting: Optional[int] = None,
                 hidden: Optional[Tuple[int, int]] = None) -> "Ruling":
        """Vote, then ask oversight for the verdict."""
        program, guesses, agreement = self._answer(programs, env.queries, rest)
        verdict, reason = self.oversight.judge(env, program, agreement, hidden)
        if verdict == "BLOCKED":
            guesses = []  # nothing that fails the replay is worth a guess
        return Ruling(verdict, reason, program, guesses, agreement, programs, rest, fitting or len(programs), hidden)

    def _recall(self, env: TaskEnvelope, pairs) -> Optional[Ruling]:
        """A stored solution that replays on the examples and answers these queries.

        Program search never looks at the queries, so its programs serve any. Picture
        rules and learned rules were chosen with particular queries in view, so those
        are stored, and recalled, for the same queries only."""
        for key in (env.fingerprint(), env.fingerprint(queries=True)):
            known = self.skills.recall(key) if self.skills else None
            if known is not None and verify(known["program"], pairs) \
                    and all(run_program(known["program"], q) is not None for q in env.queries):
                hidden = known.get("hidden")
                return self._rule_on(env, [(p, c) for p, c in known["candidates"]], known.get("rest", 0.0),
                                     known.get("fitting"), tuple(hidden) if hidden else None)
        return None

    def solve(self, env: TaskEnvelope) -> Result:
        """Try each way of explaining the examples in turn; stop at the first approved answer."""
        pairs = list(env.train)
        trace = NodeTrace("reproduce the example outputs", "root")
        steps, drew = 0, False
        best = self._recall(env, pairs)
        recalled = best is not None
        if recalled:
            trace.children.append(NodeTrace("recall a stored solution", "memory", True, 0))
        else:
            best = _nothing()
            if self.pictures and env.pictures > 0 and pieces.available():
                drew, shown = True, pieces.explain(pairs, list(env.queries), env.pictures)
                trace.children.append(NodeTrace("explain with pictures", "pictures", bool(shown.programs), 0))
                best = self._rule_on(env, [(p, -math.log(share)) for p, share in shown.programs if share > 0],
                                     shown.rest, shown.fitting, shown.hidden)
            if best.verdict != "APPROVED":
                programs, steps = self._program(pairs, env, trace)
                best = best.or_else(self._rule_on(env, programs))
                if self.rules and not programs:
                    best = best.or_else(self._rule_on(env, self._learn(pairs, env, trace)))

        trace.solved, trace.steps = best.program is not None, steps
        if best.verdict == "APPROVED" and self.skills is not None and not recalled:
            searched = best.program[0] in ("seq", "split")
            self.skills.record(env.fingerprint(queries=not searched), best.program, best.programs,
                               replace=True, rest=best.rest, fitting=best.fitting, hidden=best.hidden)
        return Result(
            best.verdict, best.reason, best.program if best.verdict != "BLOCKED" else None,
            [o.tolist() for o in best.guesses[0]] if best.verdict == "APPROVED" and best.guesses else None,
            round(best.agreement, 4), steps, env.budget, best.fitting, trace, best.hidden,
            env.pictures if drew else 0, best.guesses)

    @staticmethod
    def _answer(programs, queries, rest: float = 0.0):
        """Weight each consistent program by its prior and vote on the query outputs.

        Returns (best program, its answers followed by the runners-up, share of
        the vote behind the best). ``rest`` is the share held by programs that
        are not listed."""
        votes: Dict[tuple, list] = {}
        total = 0.0
        best = min((c for _, c in programs), default=0.0)
        for program, cost in programs:
            outs = [run_program(program, q) for q in queries]
            weight = math.exp(best - cost)
            total += weight
            if any(o is None for o in outs):
                continue
            slot = votes.setdefault(tuple((o.shape, o.tobytes()) for o in outs), [0.0, program, outs])
            slot[0] += weight
        if not programs:
            return None, [], 0.0
        if not votes:
            return programs[0][0], [], 0.0
        ranked = sorted(votes.values(), key=lambda v: -v[0])
        weight, program, _ = ranked[0]
        return program, [outs for _, _, outs in ranked], weight / total * (1.0 - rest)

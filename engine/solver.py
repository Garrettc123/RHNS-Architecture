"""Recursive solver: recall -> direct search -> split into sub-goals -> verify.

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

from engine.ops import OP_NAMES, Grid, apply_op, layer, program_size, run_program
from engine.policy import default_policy
from engine.objects import pick_induce
from engine.rules import atom_induce, halves_induce, induce, rel_induce
from engine.skills import SkillLibrary
from engine.tiles import tiles_induce


@dataclass(frozen=True)
class TaskEnvelope:
    """One request: example pairs, query inputs and a hard step budget."""
    train: Tuple[Tuple[Grid, Grid], ...]
    queries: Tuple[Grid, ...] = ()
    budget: int = 2000
    max_depth: int = 5
    min_agreement: float = 0.6

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for a, b in self.train:
            for g in (a, b):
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

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def verify(program: list, pairs: Sequence[Tuple[Grid, Grid]]) -> bool:
    """Independent check: re-run from the raw inputs, sharing no search state."""
    for a, b in pairs:
        out = run_program(program, a)
        if out is None or not np.array_equal(out, b):
            return False
    return True


class OversightAgent:
    """Single writer of the final verdict."""

    def judge(self, env: TaskEnvelope, program: Optional[list], agreement: float) -> Tuple[str, str]:
        if program is None:
            return "BLOCKED", "no program consistent with the examples within budget"
        if not verify(program, env.train):
            return "BLOCKED", "independent verification failed"
        if agreement < env.min_agreement:
            return "FLAGGED", "consistent programs disagree on the query"
        return "APPROVED", "reproduces every example; consistent programs agree on the query"


class Solver:
    EXTRA = 0.5  # share of spent steps reused to look for rival programs
    MAX_SOLUTIONS = 6

    def __init__(self, policy=None, skills: Optional[SkillLibrary] = None, split: bool = True,
                 rules: bool = True):
        self.policy = policy or default_policy()
        self.skills = skills
        self.split = split
        self.rules = rules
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

    def solve(self, env: TaskEnvelope) -> Result:
        pairs = list(env.train)
        trace = NodeTrace("reproduce the example outputs", "root")
        programs: List[Tuple[list, float]] = []
        steps = 0
        key = env.fingerprint()

        known = self.skills.recall(key) if self.skills else None
        if known is not None and verify(known["program"], pairs):
            trace.children.append(NodeTrace("recall a stored solution", "memory", True, 0))
            programs = [(p, c) for p, c in known["candidates"]]
        else:
            # Metacognitive schedule: a quick direct pass, then decomposition,
            # then the rest of the budget on a deeper direct pass.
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
            if not programs and self.rules:
                # Last resort for same-shape tasks: learn each output cell from local evidence.
                q = list(env.queries)
                found = (induce(pairs, q) or rel_induce(pairs, q) or atom_induce(pairs, q)
                         or halves_induce(pairs, q) or tiles_induce(pairs, q) or pick_induce(pairs, q))
                trace.children.append(NodeTrace("learn a cell rule", "rules", bool(found), 0))
                programs = [(program, 0.0) for program, _ in found]

        program, outputs, agreement = self._answer(programs, env.queries)
        verdict, reason = self.oversight.judge(env, program, agreement)
        trace.solved, trace.steps = program is not None, steps
        if program is not None and self.skills is not None and known is None and verdict == "APPROVED":
            self.skills.record(key, program, programs)
        return Result(
            verdict, reason, program if verdict != "BLOCKED" else None,
            [o.tolist() for o in outputs] if verdict == "APPROVED" and outputs is not None else None,
            round(agreement, 4), steps, env.budget, len(programs), trace)

    @staticmethod
    def _answer(programs, queries):
        """Weight each consistent program by its prior and vote on the query outputs."""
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
            return None, None, 0.0
        if not votes:
            return programs[0][0], None, 0.0
        weight, program, outs = max(votes.values(), key=lambda v: v[0])
        return program, outs, weight / total

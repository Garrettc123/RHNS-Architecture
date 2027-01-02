"""Skill synthesis: compress solved programs into reusable macros.

Skills are promoted only through ``improve``, which compares a validation run
with and without the new skills and rolls back if they do not help. Solutions
and promotions persist in the tenant-scoped SQLite episode store when given.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Callable, Dict, List, Optional, Tuple

from engine.ops import OPS

MAX_SKILLS = 6


class SkillLibrary:
    def __init__(self, store=None, tenant_id: str = "default", mass: float = 0.3, max_solutions: int = 10_000):
        self.store, self.tenant_id, self.mass = store, tenant_id, mass
        self.max_solutions = max_solutions
        self.skills: Dict[Tuple[str, ...], int] = {}
        self.solutions: Dict[str, dict] = {}
        if store is not None:
            for ep in store.all(tenant_id):
                if ep["action"] == "engine.solution":
                    self.solutions[ep["observation"]] = ep["metadata"]
                elif ep["action"] == "engine.skills":
                    self.skills = {tuple(ops): n for ops, n in ep["metadata"]["skills"]
                                   if all(o in OPS for o in ops)}

    def _persist(self, action: str, observation: str, outcome: str, metadata: dict) -> None:
        if self.store is not None:
            import time
            import uuid
            self.store.append(self.tenant_id, f"ep_{uuid.uuid4().hex}", time.time(),
                              action, observation, outcome, metadata)

    def macros(self) -> List[Tuple[Tuple[str, ...], float]]:
        total = sum(self.skills.values())
        return [(ops, math.log(self.mass * n / total)) for ops, n in self.skills.items()]

    def recall(self, fingerprint: str) -> Optional[dict]:
        return self.solutions.get(fingerprint)

    def record(self, fingerprint: str, program: list, candidates: list, replace: bool = False, **vote) -> None:
        """Store an approved solution. ``replace`` overwrites one that no longer serves;
        ``vote`` holds what else the verdict rested on, so that recall can report it."""
        if fingerprint in self.solutions:
            if not replace:
                return
        elif len(self.solutions) >= self.max_solutions:
            return
        entry = {"program": program, "candidates": [[p, float(c)] for p, c in candidates], **vote}
        try:
            self._persist("engine.solution", fingerprint, "verified", entry)
        except Exception:
            return  # do not cache if durable write fails
        self.solutions[fingerprint] = entry

    def _sequences(self) -> List[Tuple[str, ...]]:
        out = []

        def walk(p):
            out.append(tuple(p[1]))
            if p[0] == "split":
                for sub in p[2].values():
                    walk(sub)
        for entry in self.solutions.values():
            walk(entry["program"])
        return out

    def mine(self, min_count: int = 3) -> Dict[Tuple[str, ...], int]:
        """Rank 3-4 op fragments by description length saved.

        Two-op fragments are left to the policy: on the validation stream they
        added search cost without solving anything new.
        """
        counts: Counter = Counter()
        for seq in self._sequences():
            counts.update({seq[i:j] for i in range(len(seq)) for j in range(i + 3, min(len(seq), i + 4) + 1)})
        ranked = sorted((c for c in counts.items() if c[1] >= min_count),
                        key=lambda kv: (-(kv[1] * (len(kv[0]) - 1)), kv[0]))
        return dict(ranked[:MAX_SKILLS])

    def improve(self, score: Callable[[], Tuple[int, float]]) -> dict:
        """Adopt mined skills only if validation (solved, -steps) strictly improves."""
        before, old = score(), self.skills
        self.skills = self.mine()
        after = score() if self.skills != old else before
        adopted = after > before
        if not adopted:
            self.skills = old
        else:
            self._persist("engine.skills", f"{len(self.skills)} skills", "adopted",
                          {"skills": [[list(k), n] for k, n in self.skills.items()]})
        return {"adopted": adopted, "before": before, "after": after, "skills": len(self.skills)}

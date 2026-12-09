"""Read-only symbolic reasoning diagnostic using the tested LATS implementation.

This controller parses literal predicates, passes every candidate through a
fail-closed symbolic consistency gate, and ranks the admitted candidates by
parser confidence. Candidates the gate rejects never enter the search tree,
so they can never be returned as ``best_state``.

It is NOT a language-model planner, factual verifier, observed-reward estimator
or executor. "consistency_checked" means the extracted predicates do not
conflict with each other under the rules in ``symbolic.verifier.ConsistencyGate``;
it says nothing about whether they are true. It does not access credentials,
production systems or networks.
"""

import uuid

from reasoning.lats import LATS
from symbolic.parser import NeuralSymbolicParser
from symbolic.verifier import ConsistencyGate, predicate_key


class LATSController:
    MAX_PREDICATES = 8

    def __init__(self):
        self.parser = NeuralSymbolicParser()

    def run(self, goal: str, schema: str = "general_reasoning") -> dict:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        goal = goal.strip()
        if len(goal) > 2000:
            raise ValueError("goal exceeds the 2000-character limit")
        if schema != "general_reasoning":
            raise ValueError("only the general_reasoning schema is implemented")

        # The gate must see every parsed predicate: a predicate beyond the
        # search window can still conflict with one inside it.
        all_predicates = self.parser.parse(goal)
        gate = ConsistencyGate(all_predicates)
        rejected = gate.rejections
        predicates = all_predicates[:self.MAX_PREDICATES]
        states = [predicate_key(p) for p in predicates]
        scores = dict(zip(states, (p.confidence for p in predicates)))

        # The critic is a syntactic ranking only. No truth claims are made.
        search = LATS(
            generator=lambda s: states if s == goal else [],
            critic=lambda s: scores.get(s, 0.0),
            max_depth=1,
            n_expansions=self.MAX_PREDICATES,
            budget=1,
            validator=gate,
        )
        best = search.search(goal)
        admitted = [s for s in states if s not in rejected]

        if not states:
            status = "no_predicates"
        elif not admitted:
            status = "rejected_by_verifier"
        else:
            status = "consistency_checked"

        # Fail closed: if nothing passed the gate, return no state at all rather
        # than echoing the root goal as if it were a selected result.
        best_state = best.state if admitted and best.state != goal else ""

        return {
            "frame_id": str(uuid.uuid4()),
            "verifier_status": status,
            "operator_history": [
                f"parser: {len(all_predicates)} predicate(s) extracted, "
                f"{len(states)} in search window",
                f"verifier: {len(admitted)} admitted, {len(rejected)} rejected",
                f"lats: selected {best_state!r}" if best_state else "lats: no admissible candidate",
                "execution: skipped (read-only diagnostic)",
            ],
            "subgoal_stack": admitted,
            "rejected": [
                {"state": state, "reason": reason} for state, reason in rejected.items()
            ],
            "reward": 0.0,  # No environment or business reward was observed.
            "depth_reached": best.depth if best_state else 0,
            "tree_size": 1 + len(admitted),
            "execution_mode": "analysis_only",
            "best_state": best_state,
        }

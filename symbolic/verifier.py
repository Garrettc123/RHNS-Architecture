# symbolic/verifier.py
from typing import Dict, FrozenSet, Iterable, List, Set, Tuple
from symbolic.parser import MRLPredicate


def predicate_key(predicate: MRLPredicate) -> str:
    """Canonical state string used by the LATS controller for a predicate."""
    return f"{predicate.functor}({', '.join(predicate.arguments)})"


class ConsistencyGate:
    """Pure, deterministic internal-consistency check over one predicate set.

    This checks that the predicates do not conflict with each other under a
    fixed rule set. It does NOT check that any predicate is true in the world.

    Rules (argument comparison is case-insensitive):
      R1 reflexive    causes/depends_on/contradicts(X, X) is rejected.
      R2 cycle        causes(A, B) with causes(B, A), and the same for
                      depends_on: both sides are rejected.
      R3 exclusion    is_a(X, A) and is_a(X, B) where contradicts(A, B):
                      both memberships are rejected. Memberships derived
                      through implies(A, B) chains are included.
      R4 implication  implies(A, B) where contradicts(A, B) is rejected.

    Calling the gate never mutates it, so it is safe as a LATS validator.
    """

    REFLEXIVE_FORBIDDEN = {"causes", "depends_on", "contradicts"}
    ACYCLIC = {"causes", "depends_on"}

    def __init__(self, predicates: Iterable[MRLPredicate]):
        self.predicates = list(predicates)
        self._known = frozenset(predicate_key(p) for p in self.predicates)
        self._reasons: Dict[str, str] = {}
        self._evaluate()

    @staticmethod
    def _norm(args: List[str]) -> Tuple[str, ...]:
        return tuple(a.lower() for a in args)

    def _reject(self, predicate: MRLPredicate, reason: str) -> None:
        self._reasons.setdefault(predicate_key(predicate), reason)

    def _evaluate(self) -> None:
        exclusive: Set[FrozenSet[str]] = set()
        edges: Dict[str, Set[Tuple[str, str]]] = {f: set() for f in self.ACYCLIC}
        implies: Dict[str, Set[str]] = {}
        for p in self.predicates:
            args = self._norm(p.arguments)
            if len(args) != 2:
                continue
            if p.functor == "contradicts" and args[0] != args[1]:
                exclusive.add(frozenset(args))
            elif p.functor in self.ACYCLIC:
                edges[p.functor].add(args)
            elif p.functor == "implies":
                implies.setdefault(args[0], set()).add(args[1])

        # R3 needs the implies-closure of each class membership.
        def closure(cls: str) -> Set[str]:
            # Run to exhaustion: the visited set bounds this by the number of
            # distinct classes, so no partial closure is ever treated as verified.
            seen, frontier = {cls}, {cls}
            while frontier:
                frontier = {n for c in frontier for n in implies.get(c, ())} - seen
                seen |= frontier
            return seen

        memberships: Dict[str, List[Tuple[MRLPredicate, Set[str]]]] = {}
        for p in self.predicates:
            args = self._norm(p.arguments)
            if len(args) != 2:
                continue
            if p.functor in self.REFLEXIVE_FORBIDDEN and args[0] == args[1]:
                self._reject(p, f"R1 reflexive {p.functor} is not allowed")
                continue
            if p.functor in self.ACYCLIC and (args[1], args[0]) in edges[p.functor]:
                self._reject(p, f"R2 {p.functor} cycle between {args[0]} and {args[1]}")
            if p.functor == "implies" and frozenset(args) in exclusive:
                self._reject(p, f"R4 implies({args[0]}, {args[1]}) but they contradict")
            if p.functor == "is_a":
                memberships.setdefault(args[0], []).append((p, closure(args[1])))

        for subject, items in memberships.items():
            for i, (p, classes) in enumerate(items):
                for j, (_other, other_classes) in enumerate(items):
                    if i == j:
                        continue
                    for a in classes:
                        clash = next(
                            (b for b in other_classes if frozenset((a, b)) in exclusive),
                            None,
                        )
                        if clash is not None:
                            self._reject(
                                p, f"R3 {subject} cannot be both {a} and {clash}"
                            )
                            break
            # A single membership can also clash with itself through implies.
            for p, classes in items:
                for a in classes:
                    if any(frozenset((a, b)) in exclusive for b in classes if b != a):
                        self._reject(p, f"R3 {subject} derives mutually exclusive classes")
                        break

    @property
    def rejections(self) -> Dict[str, str]:
        return dict(self._reasons)

    def check(self, predicate: MRLPredicate) -> Tuple[bool, str]:
        """Same decision as the LATS validator: unknown predicates are rejected."""
        key = predicate_key(predicate)
        if key not in self._known:
            return False, "UNKNOWN predicate was not part of the checked set"
        reason = self._reasons.get(key)
        return (False, reason) if reason else (True, "OK")

    def __call__(self, state: str) -> bool:
        """LATS validator: True only for a known, non-conflicting predicate state."""
        return state in self._known and state not in self._reasons

class SymbolicVerifier:
    """
    Datalog-style forward-chaining verifier.
    Checks predicate consistency and detects contradictions.
    """
    def __init__(self):
        self.fact_base: List[MRLPredicate] = []
        self.contradiction_log: List[Tuple[MRLPredicate, MRLPredicate]] = []

    def load(self, predicates: List[MRLPredicate]):
        self.fact_base.extend(predicates)

    def verify(self, predicate: MRLPredicate) -> Tuple[bool, str]:
        for fact in self.fact_base:
            if (fact.functor == "contradicts" and
                set(fact.arguments) == set(predicate.arguments)):
                self.contradiction_log.append((fact, predicate))
                return False, f"CONTRADICTION: {predicate} conflicts with {fact}"
        self.fact_base.append(predicate)
        return True, "OK"

    def forward_chain(self) -> List[MRLPredicate]:
        """Apply implies rules to derive new facts."""
        derived = []
        implies_rules = [f for f in self.fact_base if f.functor == "implies"]
        for rule in implies_rules:
            antecedent, consequent = rule.arguments
            for fact in self.fact_base:
                if antecedent in fact.arguments and fact.functor == "is_a":
                    new_fact = MRLPredicate(
                        functor="is_a",
                        arguments=[consequent, fact.arguments[-1]],
                        confidence=rule.confidence * 0.9,
                        source="inference"
                    )
                    if new_fact not in self.fact_base:
                        derived.append(new_fact)
        self.fact_base.extend(derived)
        return derived

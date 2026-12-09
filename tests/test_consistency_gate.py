"""Fail-closed symbolic consistency gate used by the LATS controller."""
from reasoning.lats import LATS
from search.lats_controller import LATSController
from symbolic.parser import MRLPredicate, NeuralSymbolicParser
from symbolic.verifier import ConsistencyGate, predicate_key


def P(functor, a, b):
    return MRLPredicate(functor=functor, arguments=[a, b], confidence=0.85, source="test")


def test_consistent_set_admits_everything():
    preds = [P("is_a", "rex", "dog"), P("causes", "rain", "floods"), P("contradicts", "cat", "dog")]
    gate = ConsistencyGate(preds)
    assert gate.rejections == {}
    assert all(gate(predicate_key(p)) for p in preds)


def test_r1_reflexive_relations_rejected():
    gate = ConsistencyGate([P("causes", "x", "X"), P("is_a", "x", "x")])
    assert gate.check(P("causes", "x", "X"))[0] is False
    assert gate.check(P("is_a", "x", "x"))[0] is True


def test_r2_two_cycles_rejected():
    gate = ConsistencyGate([P("depends_on", "a", "b"), P("depends_on", "b", "a"), P("depends_on", "c", "d")])
    assert set(gate.rejections) == {"depends_on(a, b)", "depends_on(b, a)"}


def test_r3_mutually_exclusive_memberships_rejected():
    gate = ConsistencyGate([P("is_a", "rex", "cat"), P("is_a", "rex", "dog"), P("contradicts", "cat", "dog"), P("is_a", "tom", "cat")])
    assert set(gate.rejections) == {"is_a(rex, cat)", "is_a(rex, dog)"}


def test_r3_uses_implication_chain():
    preds = [
        P("is_a", "rex", "puppy"),
        P("implies", "puppy", "dog"),
        P("is_a", "rex", "cat"),
        P("contradicts", "dog", "cat"),
    ]
    gate = ConsistencyGate(preds)
    assert {"is_a(rex, puppy)", "is_a(rex, cat)"} <= set(gate.rejections)


def test_r4_implication_between_contradictions_rejected():
    gate = ConsistencyGate([P("implies", "hot", "cold"), P("contradicts", "cold", "hot")])
    assert set(gate.rejections) == {"implies(hot, cold)"}


def test_gate_is_pure_and_rejects_unknown_states():
    preds = [P("causes", "a", "b")]
    gate = ConsistencyGate(preds)
    for _ in range(3):
        assert gate("causes(a, b)") is True
    assert gate("causes(b, a)") is False
    assert gate("anything else") is False
    assert gate.rejections == {}


def test_lats_never_selects_rejected_branch_even_if_critic_prefers_it():
    preds = [P("causes", "a", "b"), P("causes", "b", "a"), P("is_a", "x", "y")]
    gate = ConsistencyGate(preds)
    states = [predicate_key(p) for p in preds]
    critic_scores = {"causes(a, b)": 0.99, "causes(b, a)": 0.98, "is_a(x, y)": 0.1}
    search = LATS(
        generator=lambda s: states if s == "root" else [],
        critic=lambda s: critic_scores.get(s, 0.0),
        max_depth=1, n_expansions=8, budget=1, validator=gate,
    )
    best = search.search("root")
    assert best.state == "is_a(x, y)"
    assert search.rejected_candidates == 2


def test_parser_output_feeds_gate():
    preds = NeuralSymbolicParser().parse("rex is a cat. rex is a dog. cat contradicts dog.")
    assert set(ConsistencyGate(preds).rejections) == {"is_a(rex, cat)", "is_a(rex, dog)"}


def test_controller_reports_rejections_and_operator_history():
    result = LATSController().run("a depends on b and b depends on a and c causes d")
    assert result["best_state"] == "causes(c, d)"
    assert result["verifier_status"] == "consistency_checked"
    assert "verifier: 1 admitted, 2 rejected" in result["operator_history"]
    assert result["tree_size"] == 2


def test_conflict_beyond_search_window_still_rejects_in_window_predicate():
    # Parser order is is_a, causes, ..., contradicts. The two is_a memberships
    # are in the 8-predicate window; the contradicts constraint is 10th.
    filler = " and ".join(f"p{i} causes q{i}" for i in range(7))
    goal = f"rex is a cat and rex is a dog and {filler} and cat contradicts dog"
    controller = LATSController()
    window = [predicate_key(p) for p in controller.parser.parse(goal)][:controller.MAX_PREDICATES]
    assert {"is_a(rex, cat)", "is_a(rex, dog)"} <= set(window)
    assert "contradicts(cat, dog)" not in window

    result = controller.run(goal)
    assert result["best_state"] not in {"is_a(rex, cat)", "is_a(rex, dog)"}
    assert not {"is_a(rex, cat)", "is_a(rex, dog)"} & set(result["subgoal_stack"])
    assert result["verifier_status"] == "consistency_checked"


def test_gate_handles_maximum_length_goal_quickly():
    import time
    goal = ("a is a b " * 250)[:2000]
    start = time.perf_counter()
    LATSController().run(goal)
    assert time.perf_counter() - start < 2.0


def test_r3_follows_implication_chains_of_any_length():
    chain = [P("implies", f"c{i}", f"c{i + 1}") for i in range(17)]
    preds = [P("is_a", "rex", "c0"), *chain, P("is_a", "rex", "cat"), P("contradicts", "c17", "cat")]
    gate = ConsistencyGate(preds)
    assert {"is_a(rex, c0)", "is_a(rex, cat)"} <= set(gate.rejections)


def test_implication_cycles_terminate():
    preds = [P("is_a", "x", "a"), P("implies", "a", "b"), P("implies", "b", "a")]
    assert ConsistencyGate(preds).rejections == {}


def test_check_rejects_unknown_and_case_variant_predicates():
    gate = ConsistencyGate([P("causes", "a", "b"), P("causes", "b", "a"), P("is_a", "x", "y")])
    assert gate.check(P("is_a", "x", "y")) == (True, "OK")
    assert gate.check(P("is_a", "q", "r"))[0] is False
    assert gate.check(P("causes", "A", "B"))[0] is False
    for p in (P("is_a", "x", "y"), P("is_a", "q", "r"), P("causes", "a", "b")):
        assert gate.check(p)[0] is gate(predicate_key(p))


def test_r3_adversarial_membership_closures_stay_fast():
    """76 memberships x 77-class closures with an unrelated contradiction.

    The previous pairwise scan did ~34M exclusion tests (several seconds per
    goal); the indexed check is linear in the closure sizes.
    """
    import time
    goal = ";".join(
        ["x is a a0"] * 76
        + [f"if a{i} then a{i + 1}" for i in range(76)]
        + ["u contradicts v"]
    )
    assert len(goal) <= 2000
    preds = NeuralSymbolicParser().parse(goal)
    start = time.perf_counter()
    gate = ConsistencyGate(preds)
    assert time.perf_counter() - start < 0.5
    assert gate.rejections == {}


def test_r3_indexed_check_still_rejects_both_sides_and_self_conflict():
    preds = [
        P("is_a", "rex", "dog"), P("is_a", "rex", "cat"), P("contradicts", "dog", "cat"),
        P("is_a", "tom", "kitten"), P("implies", "kitten", "cat"), P("implies", "kitten", "dog"),
        P("is_a", "ann", "dog"),
    ]
    rejected = ConsistencyGate(preds).rejections
    assert {"is_a(rex, dog)", "is_a(rex, cat)", "is_a(tom, kitten)"} <= set(rejected)
    assert "derives mutually exclusive" in rejected["is_a(tom, kitten)"]
    assert "is_a(ann, dog)" not in rejected

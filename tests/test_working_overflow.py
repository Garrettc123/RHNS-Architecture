from memory.working import WorkingMemory


def test_overflow_returns_displaced_oldest_first():
    w = WorkingMemory(capacity=2)
    assert w.push("a") == []
    assert w.push("b") == []
    displaced = w.push("c")
    assert [s.content for s in displaced] == ["a"]
    assert [s.content for s in w.peek(10)] == ["b", "c"]


def test_high_relevance_slot_not_silently_lost():
    w = WorkingMemory(capacity=1)
    w.push("important", relevance=1.0)
    displaced = w.push("next", relevance=1.0)
    assert [s.content for s in displaced] == ["important"]


def test_zero_capacity_returns_slot():
    w = WorkingMemory(capacity=0)
    assert [s.content for s in w.push("x")] == ["x"]
    assert w.peek(5) == []


def test_flush_cold_keeps_hot():
    w = WorkingMemory(capacity=4)
    w.push("hot", relevance=0.9)
    w.push("cold", relevance=0.1)
    assert [s.content for s in w.flush_cold(0.25)] == ["cold"]
    assert [s.content for s in w.peek(5)] == ["hot"]

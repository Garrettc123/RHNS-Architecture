from memory.controller import MemoryController


def test_overflow_is_archived_to_episodic():
    mc = MemoryController()
    cap = mc.working.capacity
    for i in range(cap + 3):
        mc.observe(f"item{i}", relevance=1.0)
    archived = [e.observation for e in mc.episodic.recall_by_outcome("archived")]
    assert archived == ["item0", "item1", "item2"]
    assert len(mc.working.slots) == cap

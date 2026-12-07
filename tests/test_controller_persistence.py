import inspect

import pytest

from memory.controller import MemoryController
from memory.episodic import EpisodicMemory

needs_db = pytest.mark.skipif(
    "db_path" not in inspect.signature(EpisodicMemory.__init__).parameters,
    reason="EpisodicMemory has no db_path yet (requires the SQLite persistence PR)",
)


def test_default_controller_is_in_memory():
    mc = MemoryController()
    assert mc.episodic.log == []
    mc.close()


@needs_db
def test_overflow_survives_controller_restart(tmp_path):
    db = str(tmp_path / "mem.db")
    mc = MemoryController(db_path=db)
    cap = mc.working.capacity
    for i in range(cap + 2):
        mc.observe(f"item{i}", relevance=1.0)
    mc.close()
    mc2 = MemoryController(db_path=db)
    archived = [e.observation for e in mc2.episodic.recall_by_outcome("archived")]
    assert archived == ["item0", "item1"]
    mc2.close()

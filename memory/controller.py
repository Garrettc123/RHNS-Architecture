# memory/controller.py
import os
import threading
from typing import Any, List, Optional

from memory.episodic import EpisodicMemory
from memory.store import SQLiteMemoryStore
from memory.working import WorkingMemory
from symbolic.knowledge_graph import KnowledgeGraph
from symbolic.parser import MRLPredicate


class MemoryController:
    """
    MemGPT-style tiered memory controller.
    Governs promotion, eviction, and consolidation across all memory tiers.

    Working memory is deliberately process-local scratch space. Episodic memory
    is durable and tenant-scoped when a ``SQLiteMemoryStore`` is supplied (or
    ``RHNS_MEMORY_DB_PATH`` is set); otherwise it is in-process only.
    Semantic memory (the knowledge graph) is still in-process only.
    """
    def __init__(self, store: Optional[SQLiteMemoryStore] = None,
                 tenant_id: str = "default"):
        if store is None:
            path = os.getenv("RHNS_MEMORY_DB_PATH", "").strip()
            store = SQLiteMemoryStore(path) if path else None
        self.working = WorkingMemory(capacity=16)
        self.episodic = EpisodicMemory(store=store, tenant_id=tenant_id)
        self.semantic = KnowledgeGraph()
        # Serializes push/archive/evict so concurrent observe() calls cannot
        # drop slots between working and episodic memory.
        self._lock = threading.RLock()

    @property
    def tenant_id(self) -> str:
        return self.episodic.tenant_id

    EVICTION_THRESHOLD = 0.25

    def observe(self, content: Any, relevance: float = 1.0, source: str = "input"):
        with self._lock:
            # A cold slot whose earlier archive failed is still pending. Archive
            # pending slots before pushing, because a push into the full,
            # bounded deque would silently drop the oldest slot. If that archive
            # fails, the new observation is rejected and the pending slots stay.
            self._archive_cold()
            # Archive hot overflow before removal. A failed store write rejects
            # the new observation instead of losing the oldest retained slot.
            if self.working.capacity == 0:
                self.episodic.record(action="evict_overflow_from_working",
                    observation=str(content), outcome="archived",
                    metadata={"source": source, "relevance": relevance})
                return
            while len(self.working.slots) >= self.working.capacity:
                slot = self.working.slots[0]
                self.episodic.record(action="evict_overflow_from_working",
                    observation=str(slot.content), outcome="archived",
                    metadata={"source": slot.source, "relevance": slot.relevance})
                self.working.slots.popleft()
            self.working.push(content, relevance=relevance, source=source)
            self._archive_cold()

    def _archive_cold(self) -> None:
        """Move cold slots to episodic memory. Caller holds ``_lock``.

        A slot leaves working memory only once its episodic record has been
        written; on a failed write the unarchived slots stay and the error
        propagates. Hot slots remain scratch space until capacity requires
        archival before eviction.
        """
        cold = [s for s in self.working.slots if s.relevance < self.EVICTION_THRESHOLD]
        if not cold:
            return
        archived = []
        try:
            for slot in cold:
                self.episodic.record(
                    action="evict_from_working",
                    observation=str(slot.content),
                    outcome="archived",
                    metadata={"source": slot.source, "relevance": slot.relevance}
                )
                archived.append(slot)
        finally:
            if archived:
                done = {id(s) for s in archived}
                self.working.slots = type(self.working.slots)(
                    (s for s in self.working.slots if id(s) not in done),
                    maxlen=self.working.capacity,
                )

    def consolidate(self, predicates: List[MRLPredicate]):
        for pred in predicates:
            self.semantic.ingest_predicate(pred)

    def working_context(self) -> str:
        slots = self.working.peek(8)
        return "\n".join([str(s.content) for s in slots])

    def retrieve_relevant(self, entities: List[str]) -> str:
        nodes = self.semantic.graph_rag_retrieve(entities, depth=2)
        return "\n".join([f"{n.id}: {n.properties}" for n in nodes])

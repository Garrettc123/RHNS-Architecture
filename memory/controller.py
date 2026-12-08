# memory/controller.py
import os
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

    @property
    def tenant_id(self) -> str:
        return self.episodic.tenant_id

    def observe(self, content: Any, relevance: float = 1.0, source: str = "input"):
        self.working.push(content, relevance=relevance, source=source)
        evicted = self.working.flush_cold(threshold=0.25)
        for slot in evicted:
            self.episodic.record(
                action="evict_from_working",
                observation=str(slot.content),
                outcome="archived",
                metadata={"source": slot.source, "relevance": slot.relevance}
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

"""Request handling for the engine's HTTP endpoints.

Validates untrusted JSON, enforces size and compute limits, and runs one
request at a time so a burst cannot pile CPU-bound searches onto the server.
Nothing here executes actions or reaches the network.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Any, Dict, Optional

from engine.goals import plan_goal
from engine.ops import to_grid
from engine.skills import SkillLibrary
from engine.solver import Solver, TaskEnvelope

MAX_PAIRS = 10
MAX_QUERIES = 3
MAX_BUDGET = 5000
DEFAULT_BUDGET = 2000
MAX_PICTURES = 400  # million cell operations for the picture search
DEFAULT_PICTURES = 100

_lock = threading.Lock()
_solver: Optional[Solver] = None


def _shared_solver() -> Solver:
    """One solver per process. Verified solutions persist when RHNS_MEMORY_DB_PATH is set."""
    global _solver
    if _solver is None:
        store = None
        path = os.getenv("RHNS_MEMORY_DB_PATH", "").strip()
        if path:
            from memory.store import SQLiteMemoryStore
            store = SQLiteMemoryStore(path)
        _solver = Solver(skills=SkillLibrary(store=store, tenant_id="engine"))
    return _solver


def parse_solve(raw: Any) -> TaskEnvelope:
    if not isinstance(raw, dict) or set(raw) - {"train", "test", "budget", "pictures"}:
        raise ValueError("body must be an object with train, optional test, optional budget and optional pictures")
    train = raw.get("train")
    if not isinstance(train, list) or not 1 <= len(train) <= MAX_PAIRS:
        raise ValueError(f"train must list 1-{MAX_PAIRS} example pairs")
    pairs = []
    for pair in train:
        if not isinstance(pair, dict) or set(pair) != {"input", "output"}:
            raise ValueError("each train pair must have exactly input and output")
        pairs.append((to_grid(pair["input"]), to_grid(pair["output"])))
    test = raw.get("test", [])
    if not isinstance(test, list) or len(test) > MAX_QUERIES:
        raise ValueError(f"test must list at most {MAX_QUERIES} grids")
    budget = raw.get("budget", DEFAULT_BUDGET)
    if type(budget) is not int or not 1 <= budget <= MAX_BUDGET:
        raise ValueError(f"budget must be an integer from 1 to {MAX_BUDGET}")
    pictures = raw.get("pictures", DEFAULT_PICTURES)
    if type(pictures) is not int or not 0 <= pictures <= MAX_PICTURES:
        raise ValueError(f"pictures must be an integer from 0 (skip the picture search) to {MAX_PICTURES}")
    return TaskEnvelope(tuple(pairs), tuple(to_grid(g) for g in test), budget, pictures)


def program_digest(program: Any) -> Optional[str]:
    if program is None:
        return None
    return hashlib.sha256(json.dumps(program, sort_keys=True).encode()).hexdigest()


def solve(raw: Any) -> Dict[str, Any]:
    envelope = parse_solve(raw)
    with _lock:
        result = _shared_solver().solve(envelope)
    out = result.to_dict()
    out["fingerprint"] = envelope.fingerprint()
    out["program_sha256"] = program_digest(result.program)
    return out


def plan(raw: Any) -> Dict[str, Any]:
    with _lock:
        return plan_goal(raw)

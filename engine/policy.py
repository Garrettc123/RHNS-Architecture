"""Learned operator prior: p(next op | current grid, target grid).

Inference is numpy-only, so the API does not need torch. Weights are trained by
``python -m engine.train``. The network only orders the search. It can never
make a wrong program pass, because acceptance is exact re-execution.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np

from engine.ops import N_COLORS, OP_INDEX, OP_NAMES, Grid

SIDE = 12
N_INPUT = 2 * SIDE * SIDE * (N_COLORS + 1)
WEIGHTS = Path(__file__).with_name("policy.npz")
_FIXED = [i for i, n in enumerate(OP_NAMES) if not n.startswith(("recolor_", "keep_")) or n == "keep_largest"]
_OFFSET = np.arange(2 * SIDE * SIDE) * (N_COLORS + 1)


def encode(current: Grid, target: Grid) -> Optional[np.ndarray]:
    """Indices of the active one-hot inputs (colour or 'outside grid' per cell)."""
    if max(current.shape + target.shape) > SIDE:
        return None
    pad = np.full((2, SIDE, SIDE), N_COLORS, dtype=np.int64)
    pad[0, :current.shape[0], :current.shape[1]] = current
    pad[1, :target.shape[0], :target.shape[1]] = target
    return pad.ravel() + _OFFSET


def applicable(current: Sequence[Grid], target: Sequence[Grid]) -> np.ndarray:
    """Symbolic mask: recolour only from colours we have to colours we need."""
    have = [set(np.unique(g).tolist()) for g in current]
    need = set().union(*(np.unique(g).tolist() for g in target))
    common = set.intersection(*have)
    idx = list(_FIXED)
    idx += [OP_INDEX[f"keep_{c}"] for c in common if c and c in need]
    idx += [OP_INDEX[f"recolor_{a}_{b}"] for a in common for b in need if a != b]
    return np.array(sorted(idx))


class UniformPolicy:
    name = "uniform"

    def log_probs(self, current: Sequence[Grid], target: Sequence[Grid]):
        idx = applicable(current, target)
        return idx, np.full(len(idx), -np.log(len(idx)))


class NeuralPolicy(UniformPolicy):
    name = "neural"

    def __init__(self, path: Path = WEIGHTS, floor: float = 0.02):
        with np.load(path, allow_pickle=False) as z:
            if z["ops"].tolist() != list(OP_NAMES):
                raise ValueError("policy weights were trained for a different op set; retrain")
            self.emb, self.b1, self.w2, self.b2, self.w3, self.b3 = (
                z[k].astype(np.float32) for k in ("emb", "b1", "w2", "b2", "w3", "b3"))
        self.floor = floor

    def logits(self, encoded: List[np.ndarray]) -> np.ndarray:
        h = np.stack([self.emb[e].sum(0) for e in encoded]) + self.b1
        h = np.maximum(h, 0) @ self.w2 + self.b2
        return np.maximum(h, 0) @ self.w3 + self.b3

    def log_probs(self, current: Sequence[Grid], target: Sequence[Grid]):
        encoded = [e for e in map(encode, current, target) if e is not None]
        if not encoded:
            return super().log_probs(current, target)  # larger than the trained size
        idx = applicable(current, target)
        z = self.logits(encoded)
        z = z - z.max(1, keepdims=True)
        z = z - np.log(np.exp(z).sum(1, keepdims=True))
        joint = z.mean(0)[idx]
        p = np.exp(joint - joint.max())
        # The uniform floor keeps every op reachable when the network is wrong.
        p = (1 - self.floor) * p / p.sum() + self.floor / len(idx)
        return idx, np.log(p)


def default_policy():
    return NeuralPolicy() if WEIGHTS.exists() else UniformPolicy()

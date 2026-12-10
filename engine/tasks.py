"""Synthetic task generator with a held-out split by program identity."""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

from engine.ops import OP_NAMES, Grid, apply_op, layer, run_ops, run_program

PLAIN = [n for n in OP_NAMES if not n.startswith("recolor_") and (not n.startswith("keep_") or n == "keep_largest")]
# Recurring motifs for the 'motif' family. The engine never sees this list.
MOTIFS = [("crop_bbox", "scale2", "flip_v"), ("gravity_down", "mirror_h", "hollow"),
          ("rot90", "sym_h", "fill_holes"), ("drop_largest", "gravity_left", "transpose")]


@dataclass
class Task:
    task_id: str
    train: List[Tuple[Grid, Grid]]
    test: List[Tuple[Grid, Optional[Grid]]]
    family: str = "external"
    length: int = 0


def held_out(ops: Sequence[str]) -> bool:
    """Programs of 3+ ops with digest % 5 == 0 are never used for training."""
    return len(ops) >= 3 and hashlib.sha256("|".join(ops).encode()).digest()[0] % 5 == 0


def random_grid(rng: random.Random, max_side: int = 7, colors: int = 3) -> Grid:
    h, w = rng.randint(3, max_side), rng.randint(3, max_side)
    palette = rng.sample(range(1, 10), colors)
    g = np.zeros((h, w), dtype=np.int8)
    if rng.random() < 0.5:
        density = rng.uniform(0.2, 0.6)
        for r in range(h):
            for c in range(w):
                if rng.random() < density:
                    g[r, c] = rng.choice(palette)
    else:
        for _ in range(rng.randint(1, 4)):
            r, c = rng.randrange(h), rng.randrange(w)
            g[r:r + rng.randint(1, 4), c:c + rng.randint(1, 4)] = rng.choice(palette)
    return g


def random_op(rng: random.Random, colors: Sequence[int]) -> str:
    if colors and rng.random() < 0.18:
        a = rng.choice(list(colors))
        if rng.random() < 0.25:
            return f"keep_{a}"
        return f"recolor_{a}_{rng.choice([c for c in range(10) if c != a])}"
    return rng.choice(PLAIN)


def trace(ops: Sequence[str], g: Grid) -> Optional[List[Grid]]:
    """All intermediate states, or None if any step fails or revisits a state."""
    states, seen = [g], {(g.shape, g.tobytes())}
    for op in ops:
        g = apply_op(op, g)
        if g is None or max(g.shape) > 12 or not g.any():
            return None
        key = (g.shape, g.tobytes())
        if key in seen:
            return None
        seen.add(key)
        states.append(g)
    return states


def _shared_palette_grids(rng: random.Random, n: int, colors: int = 3) -> List[Grid]:
    palette = rng.sample(range(1, 10), colors)
    out = []
    while len(out) < n:
        g = random_grid(rng, colors=colors)
        used = sorted(set(np.unique(g).tolist()) - {0})
        if len(used) == colors:
            lut = np.zeros(10, dtype=np.int8)
            lut[used] = palette
            out.append(lut[g])
    return out


def make_task(rng: random.Random, family: str, length: int, task_id: str, n_train: int = 3) -> Task:
    while True:
        colors = 2 if family == "split" else 3
        grids = _shared_palette_grids(rng, n_train + 1, colors)
        palette = sorted(set(np.unique(grids[0]).tolist()) - {0})
        if family == "split":
            same_shape = [o for o in PLAIN if o.startswith(("roll", "gravity", "flip", "rot180", "hollow", "sym"))]
            parts = {c: [rng.choice(same_shape) for _ in range(length)] for c in palette}
            if len({tuple(p) for p in parts.values()}) < 2:
                continue
            program = ["split", [], {str(c): ["seq", p] for c, p in parts.items()}]
            if any(trace(p, layer(g, c)) is None for c, p in parts.items() for g in grids):
                continue
            outs = [run_program(program, g) for g in grids]
            if any(o is None for o in outs):
                continue
        else:
            if family == "motif":
                ops = list(rng.choice(MOTIFS))
                while len(ops) < length:
                    ops.insert(rng.choice([0, len(ops)]), random_op(rng, palette))
            else:
                ops = [random_op(rng, palette) for _ in range(length)]
            if length >= 3 and not held_out(ops):
                continue
            traces = [trace(ops, g) for g in grids]
            if any(t is None for t in traces):
                continue
            outs = [t[-1] for t in traces]
        pairs = list(zip(grids, outs))
        return Task(task_id, pairs[:n_train], pairs[n_train:], family, length)


def training_samples(seed: int, n: int):
    """(encoded pair, first remaining op) samples. Held-out programs are skipped."""
    from engine.policy import encode
    from engine.ops import OP_INDEX
    rng = random.Random(seed)
    xs, ys = [], []
    while len(xs) < n:
        g = random_grid(rng, colors=rng.choice([1, 2, 3, 3]))
        ops = [random_op(rng, sorted(set(np.unique(g).tolist()) - {0})) for _ in range(rng.choice([1, 2, 3, 4]))]
        if any(held_out(ops[i:j]) for i in range(len(ops)) for j in range(i + 3, len(ops) + 1)):
            continue
        states = trace(ops, g)
        if states is None:
            continue
        for i, op in enumerate(ops):
            xs.append(encode(states[i], states[-1]))
            ys.append(OP_INDEX[op])
    return np.array(xs[:n], dtype=np.int32), np.array(ys[:n], dtype=np.int64)


__all__ = ["Task", "make_task", "held_out", "training_samples", "run_ops"]

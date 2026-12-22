"""Outputs made of copies of the input: scaled-up cells, tiles, self-similar grids.

When every output is a whole multiple (kh x kw) of its input, try three
explanations, each checked exactly on every example:

- blocks: each input cell becomes a kh x kw block;
- tiles: tile (r, c) is the same fixed transform of the input on every example
  (identity, flips, turns, transposes or empty);
- self-similar: kh = height and kw = width, and tile (r, c) is the input where
  input cell (r, c) is filled (or empty), and blank otherwise.
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from engine.ops import Grid

T = {
    "id": lambda g: g, "flip_h": lambda g: g[:, ::-1], "flip_v": lambda g: g[::-1],
    "rot180": lambda g: g[::-1, ::-1], "rot90": lambda g: np.rot90(g, -1), "rot270": lambda g: np.rot90(g, 1),
    "transpose": lambda g: g.T, "anti_transpose": lambda g: np.rot90(g, 2).T,
    "empty": lambda g: np.zeros_like(g),
}


def _ratio(pairs):
    ks = set()
    for a, b in pairs:
        (h, w), (H, W) = a.shape, b.shape
        if H % h or W % w:
            return None
        ks.add((H // h, W // w))
    k = ks.pop() if len(ks) == 1 else None
    return k if k and k != (1, 1) and max(k) <= 5 else None


def run_tiles(spec: dict, g: Grid) -> Optional[Grid]:
    kh, kw = spec["k"]
    h, w = g.shape
    if max(h * kh, w * kw) > 30:
        return None
    kind = spec["kind"]
    if kind == "blocks":
        return g.repeat(kh, 0).repeat(kw, 1).astype(np.int8)
    out = np.zeros((h * kh, w * kw), dtype=np.int8)
    for r in range(kh):
        for c in range(kw):
            if kind == "tiles":
                t = T[spec["tiles"][r][c]](g)
            else:
                if (kh, kw) != (h, w):
                    return None
                filled = g[r, c] != 0
                t = g if filled == (kind == "self") else np.zeros_like(g)
            if t.shape != (h, w):
                return None
            out[r * h:(r + 1) * h, c * w:(c + 1) * w] = t
    return out


def tiles_induce(pairs, queries):
    k = _ratio(pairs)
    if k is None:
        return []
    kh, kw = k
    candidates = [{"features": "tiles", "kind": "blocks", "k": [kh, kw]},
                  {"features": "tiles", "kind": "self", "k": [kh, kw]},
                  {"features": "tiles", "kind": "self_inverse", "k": [kh, kw]}]
    grid = []
    for r in range(kh):
        row = []
        for c in range(kw):
            ok = [n for n, f in T.items()
                  if all(f(a).shape == a.shape and np.array_equal(f(a), b[r * a.shape[0]:(r + 1) * a.shape[0],
                                                                             c * a.shape[1]:(c + 1) * a.shape[1]])
                         for a, b in pairs)]
            if not ok:
                row = None
                break
            row.append(ok[0])
        if row is None:
            grid = None
            break
        grid.append(row)
    if grid:
        candidates.append({"features": "tiles", "kind": "tiles", "k": [kh, kw], "tiles": grid})
    found = []
    for spec in candidates:
        if all((o := run_tiles(spec, a)) is not None and np.array_equal(o, b) for a, b in pairs):
            outs = [run_tiles(spec, q) for q in queries]
            if all(o is not None for o in outs):
                found.append((["rule", [], spec], outs))
    return found


__all__ = ["run_tiles", "tiles_induce"]

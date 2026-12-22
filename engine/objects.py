"""Object selection: the output is one object of the input, cut out.

Find the objects in the input (connected non-background cells, single-colour
or multi-colour, 4- or 8-connected), cut each one out, and look for a single
selection rule (largest, smallest, the only one with its colour, the odd shape
out, ...) that picks exactly the output on every example. Every rule that
fits votes; ties within a grid mean the rule doesn't apply to that grid.
"""
from __future__ import annotations

from collections import Counter, deque
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np

from engine.ops import Grid

Obj = Dict[str, object]


def _objects(g: Grid, conn: int, multi: bool) -> List[Obj]:
    h, w = g.shape
    dirs = [(-1, 0), (1, 0), (0, -1), (0, 1)] + ([(-1, -1), (-1, 1), (1, -1), (1, 1)] if conn == 8 else [])
    seen = np.zeros((h, w), dtype=bool)
    out = []
    for i in range(h):
        for j in range(w):
            if seen[i, j] or g[i, j] == 0:
                continue
            c, cells, q = g[i, j], [], deque([(i, j)])
            seen[i, j] = True
            while q:
                a, b = q.popleft()
                cells.append((a, b))
                for di, dj in dirs:
                    x, y = a + di, b + dj
                    if 0 <= x < h and 0 <= y < w and not seen[x, y] and g[x, y] != 0 and (multi or g[x, y] == c):
                        seen[x, y] = True
                        q.append((x, y))
            rows, cols = zip(*cells)
            r0, r1, c0, c1 = min(rows), max(rows) + 1, min(cols), max(cols) + 1
            mask = np.zeros((r1 - r0, c1 - c0), dtype=bool)
            for a, b in cells:
                mask[a - r0, b - c0] = True
            box = g[r0:r1, c0:c1]
            own = np.where(mask, box, 0).astype(np.int8)
            out.append({"cells": len(cells), "box": box.copy(), "own": own, "r0": r0, "c0": c0,
                        "area": box.size, "colors": frozenset(np.unique(own[mask]).tolist()),
                        "shape": (mask.shape, mask.tobytes())})
    return out


def _argmax(objs, key) -> Optional[Obj]:
    vals = [key(o) for o in objs]
    best = max(vals)
    return objs[vals.index(best)] if vals.count(best) == 1 else None


def _unique_by(objs, key) -> Optional[Obj]:
    counts = Counter(key(o) for o in objs)
    once = [o for o in objs if counts[key(o)] == 1]
    return once[0] if len(once) == 1 and len(objs) >= 3 else None


SELECT: Dict[str, Callable[[List[Obj]], Optional[Obj]]] = {
    "largest": lambda os: _argmax(os, lambda o: o["cells"]),
    "smallest": lambda os: _argmax(os, lambda o: -o["cells"]),
    "largest box": lambda os: _argmax(os, lambda o: o["area"]),
    "smallest box": lambda os: _argmax(os, lambda o: -o["area"]),
    "most colours": lambda os: _argmax(os, lambda o: len(o["colors"])),
    "odd shape": lambda os: _unique_by(os, lambda o: o["shape"]),
    "odd colour": lambda os: _unique_by(os, lambda o: o["colors"]),
    "topmost": lambda os: _argmax(os, lambda o: -o["r0"]),
    "bottommost": lambda os: _argmax(os, lambda o: o["r0"]),
    "leftmost": lambda os: _argmax(os, lambda o: -o["c0"]),
    "rightmost": lambda os: _argmax(os, lambda o: o["c0"]),
}
VARIANTS = [(conn, multi, crop) for multi in (True, False) for conn in (8, 4) for crop in ("box", "own")]


def pick(spec: dict, g: Grid) -> Optional[Grid]:
    objs = _objects(g, int(spec["conn"]), bool(spec["multi"]))
    sel = SELECT[spec["select"]] if spec["select"] in SELECT else None
    if sel is None:
        raise ValueError(f"unknown selector {spec['select']!r}")
    if len(objs) < 2:
        return None
    o = sel(objs)
    return None if o is None else np.asarray(o[spec["crop"]], dtype=np.int8)


def pick_induce(pairs: Sequence, queries: Sequence[Grid]):
    if not pairs or all(a.shape == b.shape for a, b in pairs):
        return []
    found = []
    for conn, multi, crop in VARIANTS:
        for name in SELECT:
            spec = {"features": "pick", "conn": conn, "multi": multi, "crop": crop, "select": name}
            if not all((o := pick(spec, a)) is not None and o.shape == b.shape and np.array_equal(o, b)
                       for a, b in pairs):
                continue
            outs = [pick(spec, q) for q in queries]
            if any(o is None for o in outs):
                continue
            found.append((["rule", [], spec], outs))
    return found


__all__ = ["pick", "pick_induce", "SELECT", "VARIANTS"]

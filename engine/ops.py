"""Primitive grid operations and the program interpreter.

A program is JSON data, never code:
  ["seq", [op, ...]]                        apply ops left to right
  ["split", [op, ...], {color: program}]    apply ops, solve each colour layer
                                            separately, overlay the results
Every op returns None when it does not apply.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional, Sequence

import numpy as np

MAX_SIDE = 30
N_COLORS = 10
Grid = np.ndarray


def to_grid(raw: Sequence[Sequence[int]]) -> Grid:
    if not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= MAX_SIDE:
        raise ValueError(f"grid must have 1-{MAX_SIDE} rows")
    width = len(raw[0]) if isinstance(raw[0], (list, tuple)) else 0
    if not 1 <= width <= MAX_SIDE:
        raise ValueError(f"grid must have 1-{MAX_SIDE} columns")
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != width:
            raise ValueError("grid rows must have equal length")
        if any(type(v) is not int or not 0 <= v < N_COLORS for v in row):
            raise ValueError("grid cells must be integers 0-9")
    return np.array(raw, dtype=np.int8)


def _gravity_down(g: Grid) -> Grid:
    order = np.argsort(g != 0, axis=0, kind="stable")
    return np.take_along_axis(g, order, axis=0)


def _components(g: Grid) -> List[List[tuple]]:
    """4-connected, single-colour, non-background components in scan order."""
    h, w = g.shape
    cells, seen, out = g.tolist(), set(), []
    for r in range(h):
        for c in range(w):
            if cells[r][c] == 0 or (r, c) in seen:
                continue
            color, stack, comp = cells[r][c], [(r, c)], []
            seen.add((r, c))
            while stack:
                y, x = stack.pop()
                comp.append((y, x))
                for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                    if 0 <= ny < h and 0 <= nx < w and (ny, nx) not in seen and cells[ny][nx] == color:
                        seen.add((ny, nx))
                        stack.append((ny, nx))
            out.append(comp)
    return out


def _largest(g: Grid, keep: bool) -> Optional[Grid]:
    comps = sorted(_components(g), key=len, reverse=True)
    if len(comps) < 2 or len(comps[0]) == len(comps[1]):
        return None  # ambiguous: no unique largest object
    out = np.zeros_like(g) if keep else g.copy()
    for y, x in comps[0]:
        out[y, x] = g[y, x] if keep else 0
    return out


def _bbox(g: Grid) -> Optional[Grid]:
    rows, cols = np.flatnonzero(g.any(1)), np.flatnonzero(g.any(0))
    return g[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1] if rows.size else None


def _fill_holes(g: Grid) -> Optional[Grid]:
    colors = np.bincount(g[g != 0].ravel(), minlength=1)
    if not colors.any():
        return None
    h, w = g.shape
    open_ = np.zeros((h, w), bool)
    stack = [(r, c) for r in range(h) for c in range(w)
             if (r in (0, h - 1) or c in (0, w - 1)) and g[r, c] == 0]
    while stack:
        y, x = stack.pop()
        if 0 <= y < h and 0 <= x < w and not open_[y, x] and g[y, x] == 0:
            open_[y, x] = True
            stack += [(y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)]
    out = g.copy()
    out[(g == 0) & ~open_] = int(colors.argmax())
    return out


def _hollow(g: Grid) -> Grid:
    p = np.pad(g, 1)
    inner = (g != 0) & (p[:-2, 1:-1] == g) & (p[2:, 1:-1] == g) & (p[1:-1, :-2] == g) & (p[1:-1, 2:] == g)
    return np.where(inner, 0, g).astype(np.int8)


def _overlay(a: Grid, b: Grid) -> Grid:
    return np.where(a != 0, a, b).astype(np.int8)


def _recolor(a: int, b: int) -> Callable[[Grid], Optional[Grid]]:
    def f(g: Grid) -> Optional[Grid]:
        mask = g == a
        return np.where(mask, b, g).astype(np.int8) if mask.any() else None
    return f


def _keep(c: int) -> Callable[[Grid], Optional[Grid]]:
    def f(g: Grid) -> Optional[Grid]:
        return np.where(g == c, g, 0).astype(np.int8) if (g == c).any() else None
    return f


OPS: Dict[str, Callable[[Grid], Optional[Grid]]] = {
    "rot90": lambda g: np.rot90(g, -1), "rot180": lambda g: np.rot90(g, 2),
    "rot270": lambda g: np.rot90(g, 1), "flip_h": lambda g: g[:, ::-1],
    "flip_v": lambda g: g[::-1], "transpose": lambda g: g.T,
    "anti_transpose": lambda g: np.rot90(g, 2).T,
    "roll_down": lambda g: np.roll(g, 1, 0), "roll_up": lambda g: np.roll(g, -1, 0),
    "roll_right": lambda g: np.roll(g, 1, 1), "roll_left": lambda g: np.roll(g, -1, 1),
    "gravity_down": _gravity_down,
    "gravity_up": lambda g: _gravity_down(g[::-1])[::-1],
    "gravity_right": lambda g: _gravity_down(g.T).T,
    "gravity_left": lambda g: _gravity_down(g[:, ::-1].T).T[:, ::-1],
    "crop_bbox": _bbox,
    "scale2": lambda g: g.repeat(2, 0).repeat(2, 1),
    "tile_h": lambda g: np.hstack([g, g]), "tile_v": lambda g: np.vstack([g, g]),
    "mirror_h": lambda g: np.hstack([g, g[:, ::-1]]),
    "mirror_v": lambda g: np.vstack([g, g[::-1]]),
    "half_top": lambda g: g[:g.shape[0] // 2] if g.shape[0] > 1 else None,
    "half_bottom": lambda g: g[-(g.shape[0] // 2):] if g.shape[0] > 1 else None,
    "half_left": lambda g: g[:, :g.shape[1] // 2] if g.shape[1] > 1 else None,
    "half_right": lambda g: g[:, -(g.shape[1] // 2):] if g.shape[1] > 1 else None,
    "trim": lambda g: g[1:-1, 1:-1] if min(g.shape) > 2 else None,
    "sym_h": lambda g: _overlay(g, g[:, ::-1]), "sym_v": lambda g: _overlay(g, g[::-1]),
    "fill_holes": _fill_holes, "hollow": _hollow,
    "keep_largest": lambda g: _largest(g, True), "drop_largest": lambda g: _largest(g, False),
}
for _c in range(1, N_COLORS):
    OPS[f"keep_{_c}"] = _keep(_c)
for _a in range(N_COLORS):
    for _b in range(N_COLORS):
        if _a != _b:
            OPS[f"recolor_{_a}_{_b}"] = _recolor(_a, _b)

OP_NAMES = tuple(OPS)
OP_INDEX = {name: i for i, name in enumerate(OP_NAMES)}


def apply_op(name: str, g: Grid) -> Optional[Grid]:
    out = OPS[name](g)
    if out is None or 0 in out.shape or max(out.shape) > MAX_SIDE:
        return None
    return np.ascontiguousarray(out, dtype=np.int8)


def layer(g: Grid, color: int) -> Grid:
    return np.where(g == color, g, 0).astype(np.int8)


def run_ops(ops: Sequence[str], g: Optional[Grid]) -> Optional[Grid]:
    for name in ops:
        if g is None:
            return None
        g = apply_op(name, g)
    return g


def run_program(program: list, g: Grid) -> Optional[Grid]:
    kind = program[0]
    g = run_ops(program[1], g)
    if g is None or kind == "seq":
        return g
    if kind == "rule":
        from engine.rules import run_rule  # local import: rules builds on this module
        return run_rule(program[2], g)
    if kind == "pictures":
        from engine.pieces import run_pictures
        return run_pictures(program[2], g)
    if kind != "split":
        raise ValueError(f"unknown program node {kind!r}")
    out = None
    present = set(np.unique(g).tolist()) - {0}
    if not present <= {int(c) for c in program[2]}:
        return None  # a colour the program has no rule for
    for color, sub in sorted(program[2].items(), key=lambda kv: int(kv[0])):
        part = run_program(sub, layer(g, int(color)))
        if part is None or (out is not None and part.shape != out.shape):
            return None
        out = part if out is None else _overlay(out, part)
    return out


def program_size(program: list) -> int:
    if program[0] == "rule":
        return len(program[1]) + 1
    if program[0] == "pictures":
        from engine.pieces import size
        return size(program[2])
    return len(program[1]) + (1 + sum(program_size(p) for p in program[2].values())
                              if program[0] == "split" else 0)

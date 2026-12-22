"""Cell-rule induction: learn each output cell from what surrounds the input cell.

Many grid tasks keep the grid's shape and decide every output cell from local
evidence: the cell's colour, its neighbours, whether it is enclosed, what it
"sees" along a row or column, the size of its object. For each candidate
feature set, from simplest to richest, we build a lookup table from the
examples and keep it only if:

1. it is consistent (no feature value maps to two output colours),
2. leaving out any one example, a table built from the rest predicts no cell
   of the left-out example wrongly, and
3. every cell of every test input has a feature value the table has seen.

Feature sets that pass vote on the answer. The rule is a program like any
other: it is replayed on the examples before an answer is returned, and with
no passing feature set the solver abstains.
"""
from __future__ import annotations

from collections import deque
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from engine.ops import Grid

Key = Tuple[int, ...]
DIRS4 = ((-1, 0), (1, 0), (0, -1), (0, 1))
DIRS8 = DIRS4 + ((-1, -1), (-1, 1), (1, -1), (1, 1))
MAX_TABLE = 4000


def _neigh(g: Grid, dirs) -> np.ndarray:
    h, w = g.shape
    pad = np.full((h + 2, w + 2), -1, dtype=np.int16)
    pad[1:-1, 1:-1] = g
    return np.stack([pad[1 + di:1 + di + h, 1 + dj:1 + dj + w] for di, dj in dirs], axis=-1)


def _enclosed(g: Grid) -> np.ndarray:
    """True for background cells whose 4-connected background region misses the border."""
    h, w = g.shape
    outside = np.zeros((h, w), dtype=bool)
    q = deque((i, j) for i in range(h) for j in range(w)
              if (i in (0, h - 1) or j in (0, w - 1)) and g[i, j] == 0)
    for i, j in q:
        outside[i, j] = True
    while q:
        i, j = q.popleft()
        for di, dj in DIRS4:
            a, b = i + di, j + dj
            if 0 <= a < h and 0 <= b < w and not outside[a, b] and g[a, b] == 0:
                outside[a, b] = True
                q.append((a, b))
    return (g == 0) & ~outside


def _rays(g: Grid, dirs) -> np.ndarray:
    """For each direction, the first non-background colour seen from the cell (0: none)."""
    h, w = g.shape
    out = np.zeros((h, w, len(dirs)), dtype=np.int16)
    for k, (di, dj) in enumerate(dirs):
        for i in range(h):
            for j in range(w):
                a, b = i + di, j + dj
                while 0 <= a < h and 0 <= b < w and g[a, b] == 0:
                    a, b = a + di, b + dj
                out[i, j, k] = g[a, b] if 0 <= a < h and 0 <= b < w else 0
    return out


def _sizes(g: Grid) -> np.ndarray:
    """Size of the cell's 4-connected single-colour object (background cells: 0), capped at 9."""
    h, w = g.shape
    size = np.zeros((h, w), dtype=np.int16)
    seen = np.zeros((h, w), dtype=bool)
    for i in range(h):
        for j in range(w):
            if seen[i, j] or g[i, j] == 0:
                continue
            c, comp, q = g[i, j], [], deque([(i, j)])
            seen[i, j] = True
            while q:
                a, b = q.popleft()
                comp.append((a, b))
                for di, dj in DIRS4:
                    x, y = a + di, b + dj
                    if 0 <= x < h and 0 <= y < w and not seen[x, y] and g[x, y] == c:
                        seen[x, y] = True
                        q.append((x, y))
            for a, b in comp:
                size[a, b] = min(len(comp), 9)
    return size


def _rowcol(g: Grid) -> np.ndarray:
    """Bit masks of the colours present in the cell's row and in its column."""
    bits = np.where(g > 0, 1 << g.astype(np.int64), 0)
    rows = np.bitwise_or.reduce(bits, axis=1)
    cols = np.bitwise_or.reduce(bits, axis=0)
    h, w = g.shape
    return np.stack([np.repeat(rows[:, None], w, 1), np.repeat(cols[None, :], h, 0)], axis=-1)


def _counts8(g: Grid) -> np.ndarray:
    n = _neigh(g, DIRS8)
    return np.stack([(n == c).sum(-1) for c in range(1, 10)], axis=-1)


def _parity(g: Grid, m: int) -> np.ndarray:
    h, w = g.shape
    i, j = np.indices((h, w))
    return np.stack([i % m, j % m], axis=-1)


BASIC: Dict[str, Callable[[Grid], np.ndarray]] = {
    "n4": lambda g: _neigh(g, DIRS4),
    "n8": lambda g: _neigh(g, DIRS8),
    "enclosed": lambda g: _enclosed(g)[..., None],
    "size": lambda g: _sizes(g)[..., None],
    "rays4": lambda g: _rays(g, DIRS4),
    "rays8": lambda g: _rays(g, DIRS8),
    "rowcol": _rowcol,
    "count8": _counts8,
    "mod2": lambda g: _parity(g, 2),
    "mod3": lambda g: _parity(g, 3),
}

# Simplest first: the first passing set is the answer, the rest vote.
FEATURE_SETS: Tuple[Tuple[str, ...], ...] = (
    (), ("enclosed",), ("size",), ("n4",), ("rowcol",), ("rays4",), ("mod2",), ("mod3",),
    ("count8",), ("n8",), ("rays8",), ("n4", "enclosed"), ("rays4", "enclosed"),
    ("n4", "size"), ("n4", "rays4"), ("size", "rays4"), ("n8", "enclosed"),
)
NAMES = {"+".join(fs) or "colour": fs for fs in FEATURE_SETS}


def features(g: Grid, names: Sequence[str]) -> np.ndarray:
    parts = [g[..., None].astype(np.int64)] + [BASIC[n](g).astype(np.int64) for n in names]
    return np.concatenate(parts, axis=-1)


def _keys(g: Grid, names) -> List[Key]:
    f = features(g, names)
    return [tuple(v) for v in f.reshape(-1, f.shape[-1]).tolist()]


def learn(pairs: Sequence[Tuple[Grid, Grid]], names) -> Optional[Dict[Key, int]]:
    table: Dict[Key, int] = {}
    for a, b in pairs:
        if a.shape != b.shape:
            return None
        for k, v in zip(_keys(a, names), b.ravel().tolist()):
            if table.setdefault(k, v) != v or len(table) > MAX_TABLE:
                return None
    return table


def apply(table: Dict[Key, int], g: Grid, names) -> Optional[Grid]:
    out = []
    for k in _keys(g, names):
        if k not in table:
            return None
        out.append(table[k])
    return np.array(out, dtype=np.int8).reshape(g.shape)


def _holds_out(pairs, names) -> bool:
    """Leave-one-out: a table from the other examples never mispredicts the left-out one."""
    if len(pairs) < 2:
        return True
    for k in range(len(pairs)):
        rest = learn([p for i, p in enumerate(pairs) if i != k], names)
        if rest is None:
            return False
        a, b = pairs[k]
        for key, v in zip(_keys(a, names), b.ravel().tolist()):
            if key in rest and rest[key] != v:
                return False
    return True


def induce(pairs: Sequence[Tuple[Grid, Grid]], queries: Sequence[Grid]):
    """Return [(program, outputs)] for every feature set that passes, simplest first."""
    if not pairs or any(a.shape != b.shape for a, b in pairs):
        return []
    if all(np.array_equal(a, b) for a, b in pairs):
        return []  # identity is the search's job
    found = []
    for name, names in NAMES.items():
        table = learn(pairs, names)
        if table is None or not _holds_out(pairs, names):
            continue
        outs = [apply(table, q, names) for q in queries]
        if any(o is None for o in outs):
            continue
        program = ["rule", [], {"features": name, "table": [[list(k), v] for k, v in table.items()]}]
        found.append((program, outs))
    return found


# ---------------------------------------------------------------------------
# Colour-relative rules. Keys describe neighbours by their relation to the
# cell (same colour, background, other colour, outside the grid), and the
# output is explained by actions rather than fixed colours: keep the cell's
# colour, use a fixed colour, copy neighbour k, or copy the first colour seen
# along ray k. A key keeps every action consistent with all its cells; if the
# surviving actions disagree on a test cell, that cell is unknown and the rule
# gives no answer.

KEEP, ABS, NB, RAY = 0, 10, 30, 50


def _roles(values: np.ndarray, cell: np.ndarray) -> np.ndarray:
    c = cell[..., None]
    return np.where(values == -1, 3, np.where(values == 0, 0, np.where(values == c, 1, 2)))


def _ray_roles(values: np.ndarray, cell: np.ndarray) -> np.ndarray:
    c = cell[..., None]
    return np.where(values == 0, 0, np.where(values == c, 1, 2))


REL: Dict[str, Callable[[Grid], np.ndarray]] = {
    "n4r": lambda g: _roles(_neigh(g, DIRS4), g),
    "n8r": lambda g: _roles(_neigh(g, DIRS8), g),
    "rays4r": lambda g: _ray_roles(_rays(g, DIRS4), g),
    "rays8r": lambda g: _ray_roles(_rays(g, DIRS8), g),
    "enclosed": BASIC["enclosed"],
    "size": BASIC["size"],
}

REL_SETS: Tuple[Tuple[str, ...], ...] = (
    ("filled", "n4r"), ("filled", "n8r"), ("filled", "rays4r"), ("filled", "rays8r"),
    ("filled", "enclosed", "rays4r"), ("filled", "n4r", "enclosed"),
    ("colour", "n4r"), ("colour", "n8r"), ("colour", "rays4r"), ("colour", "rays8r"),
    ("colour", "size", "n4r"),
)
REL_NAMES = {"rel:" + "+".join(fs): fs for fs in REL_SETS}


def _rel_keys(g: Grid, names) -> List[Key]:
    head = (g > 0) if names[0] == "filled" else g
    parts = [head[..., None].astype(np.int64)] + [REL[n](g).astype(np.int64) for n in names[1:]]
    f = np.concatenate(parts, axis=-1)
    return [tuple(v) for v in f.reshape(-1, f.shape[-1]).tolist()]


def _sources(g: Grid):
    return _neigh(g, DIRS8).reshape(-1, 8).tolist(), _rays(g, DIRS8).reshape(-1, 8).tolist()


def _explain(a: int, v: int, nb, ray) -> set:
    acts = {ABS + v}
    if a == v:
        acts.add(KEEP)
    acts.update(NB + k for k, x in enumerate(nb) if x == v)
    acts.update(RAY + k for k, x in enumerate(ray) if x == v and x != 0)
    return acts


def _act(act: int, a: int, nb, ray) -> Optional[int]:
    if act == KEEP:
        return a
    if act < NB:
        return act - ABS
    if act < RAY:
        x = nb[act - NB]
        return x if x >= 0 else None
    x = ray[act - RAY]
    return x if x > 0 else None


def rel_learn(pairs, names) -> Optional[Dict[Key, set]]:
    table: Dict[Key, set] = {}
    for a, b in pairs:
        if a.shape != b.shape:
            return None
        nbs, rays = _sources(a)
        for k, c, v, nb, ray in zip(_rel_keys(a, names), a.ravel().tolist(), b.ravel().tolist(), nbs, rays):
            acts = _explain(c, v, nb, ray)
            if k in table:
                table[k] &= acts
                if not table[k]:
                    return None
            else:
                table[k] = acts
        if len(table) > MAX_TABLE:
            return None
    return table


# When explanations disagree on a new cell, "prefer" mode takes the most
# relational one: keep the colour, then copy along a ray, then copy a
# neighbour, then a fixed colour. "strict" mode calls the cell unknown.
_ORDER = (KEEP, RAY, NB, ABS)


def _rank(act: int) -> Tuple[int, int]:
    group = KEEP if act == KEEP else ABS if act < NB else NB if act < RAY else RAY
    return _ORDER.index(group), act


def rel_apply(table: Dict[Key, set], g: Grid, names, mode: str = "strict") -> Optional[Grid]:
    nbs, rays = _sources(g)
    out = []
    for k, c, nb, ray in zip(_rel_keys(g, names), g.ravel().tolist(), nbs, rays):
        if k not in table:
            return None
        if mode == "prefer":
            v = _act(min(table[k], key=_rank), c, nb, ray)
            if v is None:
                return None
            out.append(v)
            continue
        vals = {_act(x, c, nb, ray) for x in table[k]}
        if len(vals) != 1 or None in vals:
            return None  # surviving explanations disagree here: unknown
        out.append(vals.pop())
    return np.array(out, dtype=np.int8).reshape(g.shape)


def _rel_holds_out(pairs, names) -> bool:
    if len(pairs) < 2:
        return True
    for k in range(len(pairs)):
        rest = rel_learn([p for i, p in enumerate(pairs) if i != k], names)
        if rest is None:
            return False
        a, b = pairs[k]
        nbs, rays = _sources(a)
        for key, c, v, nb, ray in zip(_rel_keys(a, names), a.ravel().tolist(), b.ravel().tolist(), nbs, rays):
            if key in rest:
                vals = {_act(x, c, nb, ray) for x in rest[key]}
                if len(vals) == 1 and vals != {v}:
                    return False
    return True


def rel_induce(pairs, queries):
    if not pairs or any(a.shape != b.shape for a, b in pairs) or all(np.array_equal(a, b) for a, b in pairs):
        return []
    found = []
    for name, names in REL_NAMES.items():
        table = rel_learn(pairs, names)
        if table is None or not _rel_holds_out(pairs, names):
            continue
        for mode in ("strict",):
            outs = [rel_apply(table, q, names, mode) for q in queries]
            if all(o is not None for o in outs):
                spec = {"features": name, "mode": mode, "table": [[list(k), sorted(v)] for k, v in table.items()]}
                found.append((["rule", [], spec], outs))
                break
    return found


# ---------------------------------------------------------------------------
# Smallest sufficient evidence. Each "atom" is one fact about a cell (its
# colour, the colour of one neighbour, the first colour along one ray, ...).
# We look for the smallest set of atoms, up to three, whose values decide the
# output colour on every example, survive leave-one-out, and cover the test
# inputs. Every minimal set that passes votes; the solver abstains when they
# disagree.

ATOM_BASE = 1024
MAX_ATOMS = 3


def atoms(g: Grid) -> Dict[str, np.ndarray]:
    """Every atom for every cell, flattened, as non-negative ints < ATOM_BASE."""
    n8 = _neigh(g, DIRS8)
    r8 = _rays(g, DIRS8)
    rc = _rowcol(g)
    i, j = np.indices(g.shape)
    out = {"c": g + 1}
    out.update({f"n{k}": n8[..., k] + 1 for k in range(8)})
    out.update({f"r{k}": r8[..., k] for k in range(8)})
    out["enc"] = _enclosed(g).astype(np.int64)
    out["size"] = _sizes(g)
    out["row"], out["col"] = rc[..., 0], rc[..., 1]
    out["i2"], out["j2"], out["i3"], out["j3"] = i % 2, j % 2, i % 3, j % 3
    out["cnt"] = (n8 > 0).sum(-1)
    return {k: np.asarray(v, dtype=np.int64).ravel() for k, v in out.items()}


ATOM_NAMES = tuple(atoms(np.zeros((2, 2), dtype=np.int8)).keys())


def _atom_key(table: Dict[str, np.ndarray], names) -> np.ndarray:
    key = np.zeros_like(table[names[0]])
    for n in names:
        key = key * ATOM_BASE + table[n]
    return key


def _fit(keys: np.ndarray, outs: np.ndarray):
    """Unique keys and their outputs, or None if any key maps to two outputs."""
    order = np.argsort(keys, kind="stable")
    k, o = keys[order], outs[order]
    first = np.r_[True, k[1:] != k[:-1]]
    starts = np.flatnonzero(first)
    lo, hi = np.minimum.reduceat(o, starts), np.maximum.reduceat(o, starts)
    if (lo != hi).any():
        return None
    return k[starts], lo


def _lookup(fit, keys: np.ndarray):
    uk, uo = fit
    pos = np.clip(np.searchsorted(uk, keys), 0, len(uk) - 1)
    hit = uk[pos] == keys
    return hit, uo[pos]


def atom_induce(pairs, queries, max_atoms: int = MAX_ATOMS):
    from itertools import combinations
    if not pairs or any(a.shape != b.shape for a, b in pairs) or all(np.array_equal(a, b) for a, b in pairs):
        return []
    ex = [atoms(a) for a, _ in pairs]
    outs = [b.ravel().astype(np.int64) for _, b in pairs]
    qs = [atoms(q) for q in queries]
    allx = {n: np.concatenate([e[n] for e in ex]) for n in ATOM_NAMES}
    ally = np.concatenate(outs)
    for size in range(1, max_atoms + 1):
        found = []
        for names in combinations(ATOM_NAMES, size):
            fit = _fit(_atom_key(allx, names), ally)
            if fit is None or len(fit[0]) > MAX_TABLE:
                continue
            preds = []
            for q in qs:
                hit, val = _lookup(fit, _atom_key(q, names))
                if not hit.all():
                    break
                preds.append(val)
            if len(preds) != len(qs):
                continue
            ok = True
            for k in range(len(pairs)) if len(pairs) > 1 else ():
                rest = [i for i in range(len(pairs)) if i != k]
                part = _fit(np.concatenate([_atom_key(ex[i], names) for i in rest]),
                            np.concatenate([outs[i] for i in rest]))
                if part is None:
                    ok = False
                    break
                hit, val = _lookup(part, _atom_key(ex[k], names))
                if (val[hit] != outs[k][hit]).any():
                    ok = False
                    break
            if not ok:
                continue
            spec = {"features": "atoms", "atoms": list(names),
                    "table": [[int(k), int(v)] for k, v in zip(*fit)]}
            found.append((["rule", [], spec],
                          [p.astype(np.int8).reshape(q.shape) for p, q in zip(preds, queries)]))
        if found:
            return found
    return []


def _run_atoms(spec: dict, g: Grid) -> Optional[Grid]:
    names = spec["atoms"]
    if not names or any(n not in ATOM_NAMES for n in names):
        raise ValueError("unknown atom")
    uk = np.array([k for k, _ in spec["table"]], dtype=np.int64)
    uo = np.array([v for _, v in spec["table"]], dtype=np.int64)
    order = np.argsort(uk)
    hit, val = _lookup((uk[order], uo[order]), _atom_key(atoms(g), names))
    if not hit.all():
        return None
    return val.astype(np.int8).reshape(g.shape)


def _cut(g: Grid, how: str, oh: int, ow: int):
    """Split g into two parts of shape (oh, ow), with or without a separator line between."""
    h, w = g.shape
    if how == "lr" and h == oh and w in (2 * ow, 2 * ow + 1):
        return g[:, :ow], g[:, w - ow:]
    if how == "tb" and w == ow and h in (2 * oh, 2 * oh + 1):
        return g[:oh], g[h - oh:]
    return None


def halves_induce(pairs, queries):
    """Output cell decided by the two matching cells of the input's halves (AND, OR, XOR...)."""
    if not pairs or all(a.shape == b.shape for a, b in pairs):
        return []
    found = []
    for how in ("lr", "tb"):
        parts = [_cut(a, how, *b.shape) for a, b in pairs]
        if any(p is None for p in parts):
            continue
        table: Dict[Key, int] = {}
        ok = True
        for (x, y), (_, b) in zip(parts, pairs):
            for k, v in zip(zip(x.ravel().tolist(), y.ravel().tolist()), b.ravel().tolist()):
                if table.setdefault(k, v) != v:
                    ok = False
        if not ok:
            continue
        outs = []
        for q in queries:
            h, w = q.shape
            shape = (h, (w - (w % 2)) // 2) if how == "lr" else ((h - (h % 2)) // 2, w)
            cut = _cut(q, how, *shape)
            if cut is None or any(k not in table for k in zip(cut[0].ravel().tolist(), cut[1].ravel().tolist())):
                outs = None
                break
            outs.append(np.array([table[k] for k in zip(cut[0].ravel().tolist(), cut[1].ravel().tolist())],
                                 dtype=np.int8).reshape(shape))
        if outs is None:
            continue
        spec = {"features": "halves", "how": how, "table": [[list(k), v] for k, v in table.items()]}
        found.append((["rule", [], spec], outs))
    return found


def _run_halves(spec: dict, g: Grid) -> Optional[Grid]:
    h, w = g.shape
    how = spec["how"]
    shape = (h, (w - (w % 2)) // 2) if how == "lr" else ((h - (h % 2)) // 2, w)
    cut = _cut(g, how, *shape)
    if cut is None or min(shape) < 1:
        return None
    table = {tuple(k): int(v) for k, v in spec["table"]}
    keys = list(zip(cut[0].ravel().tolist(), cut[1].ravel().tolist()))
    if any(k not in table for k in keys):
        return None
    return np.array([table[k] for k in keys], dtype=np.int8).reshape(shape)


def run_rule(spec: dict, g: Grid) -> Optional[Grid]:
    if spec.get("features") == "atoms":
        return _run_atoms(spec, g)
    if spec.get("features") == "halves":
        return _run_halves(spec, g)
    if spec.get("features") == "pick":
        from engine.objects import pick
        return pick(spec, g)
    if spec.get("features") == "tiles":
        from engine.tiles import run_tiles
        return run_tiles(spec, g)
    if spec.get("features") in REL_NAMES:
        names = REL_NAMES[spec["features"]]
        return rel_apply({tuple(k): set(v) for k, v in spec["table"]}, g, names, spec.get("mode", "strict"))
    names = NAMES.get(spec.get("features"))
    if names is None:
        raise ValueError(f"unknown feature set {spec.get('features')!r}")
    table = {tuple(k): int(v) for k, v in spec["table"]}
    return apply(table, g, names)


__all__ = ["FEATURE_SETS", "NAMES", "REL_NAMES", "induce", "rel_induce", "atom_induce", "halves_induce", "run_rule", "learn", "apply", "features"]

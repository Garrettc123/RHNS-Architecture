"""Picture search: explain grid examples with small drawings made from the input.

The heavy lifting is a C library, ``engine/native/pieces.c``. It draws many
thousands of pictures from every example input (cut it, fill it, sort its
objects, extend its lines, ...), then looks for the shortest rule that builds
the outputs out of those pictures. Every rule that reproduces all examples
votes on the test answer, and shorter rules count for more.

This module loads the library and *replays* rules: a replay starts from one raw
grid and shares no state with the search, so it is an independent check.

Build the library once with ``python -m engine.pieces build`` (any C compiler).
Without it ``available()`` is False and the solver falls back to its Python
search.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

import numpy as np

NATIVE = Path(__file__).resolve().parent / "native"
SOURCE = NATIVE / "pieces.c"
LIBRARY = NATIVE / "libpieces.so"
MAX_GRIDS = 16   # examples plus test inputs in one call
MAX_CASES = 8    # a rule never has more cases than this
MAX_PATH = 24    # nor a picture more operations
_BUFFER = 1 << 20
FLAGS = ("-O3", "-shared", "-fPIC", "-fno-math-errno", "-ffp-contract=off")

Grid = np.ndarray
_lock = threading.Lock()  # the library keeps its working memory in globals
_lib: Optional[ctypes.CDLL] = None
_tried = False


def build(out: Path = LIBRARY, deep: bool = False) -> Path:
    """Compile the C source. Raises RuntimeError with the compiler's message.

    The flags avoid instructions and rounding that only some machines have (they
    gained no speed), so a build runs anywhere with the same processor family and
    gives the same answers. ``deep`` raises every limit on pictures and rules by
    four; give it more budget and about 1 GB. A process that has already loaded a
    library from ``out`` keeps the old one.
    """
    cc = os.getenv("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc:
        raise RuntimeError("no C compiler found (set CC)")
    out = Path(out)
    part = out.with_name(f"{out.name}.{os.getpid()}.part")
    done = subprocess.run([*cc.split(), *FLAGS, f"-DSCALE={4 if deep else 1}", str(SOURCE), "-lm", "-o", str(part)],
                          capture_output=True, text=True)
    if done.returncode:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"compiling {SOURCE.name} failed:\n{done.stderr[-2000:]}")
    os.replace(part, out)  # never leave a half-written library behind
    return out


def _load() -> Optional[ctypes.CDLL]:
    global _lib, _tried
    if _tried:
        return _lib
    with _lock:
        if not _tried:
            path = Path(os.getenv("RHNS_PIECES_LIB") or LIBRARY)
            try:
                lib = ctypes.CDLL(str(path)) if path.is_file() else None
                if lib is not None:
                    lib.pieces_setup.argtypes = [ctypes.c_int]
                    lib.pieces_solve.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
                    lib.pieces_render.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p]
                    lib.pieces_ops.argtypes = [ctypes.c_char_p, ctypes.c_int]
                    if not lib.pieces_setup(max(64, int(os.getenv("RHNS_PIECES_MB", "384")))):
                        lib = None
            except (OSError, AttributeError, ValueError):
                lib = None  # wrong platform, stale build or bad setting: behave as if it were absent
            _lib, _tried = lib, True
    return _lib


def reload() -> bool:
    """Look for the library again, for example after a first ``build`` or a changed
    RHNS_PIECES_LIB. The system keeps a library it has loaded, so a rebuild at the
    same path needs a new process."""
    global _lib, _tried
    with _lock:
        _lib, _tried = None, False
    return available()


def available() -> bool:
    return _load() is not None


def operations() -> List[str]:
    lib = _load()
    if lib is None:
        return []
    out = ctypes.create_string_buffer(1 << 16)
    with _lock:
        lib.pieces_ops(out, len(out))
    return out.value.decode().split("\n")[:-1]


def _pack(g: Grid) -> bytes:
    """Height, width, cells. Everything that reaches the C code goes through here."""
    g = np.asarray(g)
    if g.ndim != 2 or g.dtype.kind not in "iu" or not (1 <= g.shape[0] <= 30 and 1 <= g.shape[1] <= 30) or g.min() < 0 or g.max() > 9:
        raise ValueError("a grid must be 1-30 by 1-30 whole numbers from 0 to 9")
    return bytes(g.shape) + np.ascontiguousarray(g, dtype=np.uint8).tobytes()


def search(pairs: Sequence[Tuple[Grid, Grid]], queries: Sequence[Grid], budget: int = 100,
           check: bool = False) -> Optional[dict]:
    """Raw result of the C search, or None. ``budget`` is in million cell operations."""
    lib = _load()
    if lib is None or not pairs or not queries or len(pairs) + len(queries) > MAX_GRIDS:
        return None
    data = bytes([len(pairs), len(queries)]) + b"".join(_pack(a) + _pack(b) for a, b in pairs) + b"".join(map(_pack, queries))
    out = ctypes.create_string_buffer(_BUFFER)
    with _lock:
        n = lib.pieces_solve(data, max(1, int(budget)), int(check), out, len(out))
    return json.loads(out.raw[:n].decode()) if n > 0 else None


@dataclass(frozen=True)
class Explanation:
    programs: List[Tuple[list, float]]  # up to three, each with its share of the vote
    rest: float                         # share held by every other answer
    fitting: int                        # number of rules that reproduce all examples
    hidden: Tuple[int, int]             # (predicted, tried): each example hidden in turn


def explain(pairs, queries, budget: int = 100) -> Explanation:
    """Search, and measure the search on these examples by hiding each one from it in turn."""
    found = search(pairs, list(queries) or [pairs[0][0]], budget, check=True)
    if not found or not found["answers"]:
        return Explanation([], 0.0, 0, (0, 0))
    canvas = all(a.shape == b.shape for a, b in pairs)
    programs = [(["pictures", [], {"canvas": canvas, "rule": a["rule"]}], float(a["share"])) for a in found["answers"]]
    return Explanation(programs, max(0.0, 1.0 - sum(share for _, share in programs)), int(found["rules"]),
                       (int(found["hidden"][0]), int(found["hidden"][1])))


# -- replay ------------------------------------------------------------------

def render(path: Sequence[str], g: Grid, canvas: bool = False) -> Optional[Grid]:
    """Redo one picture from the raw grid. None if an operation does not apply."""
    lib = _load()
    if lib is None or len(path) > MAX_PATH or not all(isinstance(p, str) and "\n" not in p and "\0" not in p for p in path):
        return None
    out = ctypes.create_string_buffer(2 + 30 * 30)
    with _lock:
        ok = lib.pieces_render("\n".join(path).encode(), _pack(g), int(canvas), out)
    if ok != 1:
        return None
    h, w = out.raw[0], out.raw[1]
    return np.frombuffer(out.raw[2:2 + h * w], dtype=np.uint8).reshape(h, w).astype(np.int8)


def _layer(pic: Any, g: Grid, canvas: bool):
    """A picture (array), or one colour or number for the whole grid (int)."""
    if "colour" in pic:
        return int(pic["colour"])
    if "value" in pic:
        cell = render(pic["value"], g)
        return int(cell[0, 0]) if cell is not None and cell.shape == (1, 1) else None
    return render(pic["picture"], g, canvas)


def run_pictures(spec: dict, g: Grid) -> Optional[Grid]:
    """Apply a rule found by ``explain`` to one grid, starting from nothing else."""
    rule, canvas = spec["rule"], bool(spec["canvas"])
    if rule["kind"] == "cases":
        if len(rule["cases"]) > MAX_CASES:
            return None
        pics = [p for c in rule["cases"] for p in (c["if"], c["then"])] + [rule["else"]]
    else:
        pics = rule["of"]
    layers = [_layer(p, g, canvas) for p in pics]
    if any(x is None for x in layers):
        return None
    shapes = {x.shape for x in layers if not isinstance(x, int)} or ({g.shape} if canvas else set())
    if len(shapes) != 1:
        return None
    shape = shapes.pop()
    layers = [np.full(shape, x, np.int8) if isinstance(x, int) else x for x in layers]
    if rule["kind"] == "cases":
        out = layers[-1].copy()
        for k in range(len(rule["cases"]) - 1, -1, -1):  # the first case that holds wins, so paint backwards
            case, seen = rule["cases"][k], layers[2 * k]
            if "is not" in case:
                on = seen != case["is not"]
            else:
                on = seen != 0 if case["is"] == "filled" else seen == 0 if case["is"] == "blank" else seen == case["is"]
            out[on] = layers[2 * k + 1][on]
        return out
    out = np.full(shape, -1, np.int8)
    for *key, y in rule["table"]:
        on = np.ones(shape, bool)
        for layer, x in zip(layers, key):
            on &= layer == x
        out[on] = y
    return out if out.min() >= 0 else None  # a combination the examples never showed


def size(spec: dict) -> int:
    """Number of operations in a rule, counting repeats once."""
    rule = spec["rule"]
    pics = [p for c in rule["cases"] for p in (c["if"], c["then"])] + [rule["else"]] if rule["kind"] == "cases" else rule["of"]
    steps = {tuple(path[:i + 1]) for p in pics for path in [p.get("picture") or p.get("value") or []] for i in range(len(path))}
    return len(steps) + len(rule.get("cases", rule.get("table", [])))


def describe(spec: dict) -> str:
    """The rule in plain words."""
    def name(p):
        if "colour" in p:
            return f"colour {p['colour']}" if p["colour"] else "blank"
        path = p.get("picture", p.get("value"))
        return "the input" if not path else "[" + ", then ".join(path) + "]"
    rule = spec["rule"]
    if rule["kind"] == "map":
        return f"recolour {name(rule['of'][0])}: " + ", ".join(f"{x} to {y}" for x, y in rule["table"])
    if rule["kind"] == "table":
        a, b = map(name, rule["of"])
        return f"look up {a} and {b}: " + ", ".join(f"{x} and {y} give {z}" for x, y, z in rule["table"])
    if not rule["cases"]:
        return name(rule["else"])

    def test(c):
        return f"is not {c['is not']}" if "is not" in c else f"is {c['is']}"
    return "; ".join(f"where {name(c['if'])} {test(c)}, use {name(c['then'])}" for c in rule["cases"]) + f"; elsewhere use {name(rule['else'])}"


if __name__ == "__main__":
    if sys.argv[1:] != ["build"]:
        raise SystemExit("usage: python -m engine.pieces build")
    print("built", build())

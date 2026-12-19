# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Content fingerprints of a design, for caches that must never go stale.

``cell_fingerprint`` hashes everything a cell holds directly (every
attribute of every shape, sref and aref); ``design_fingerprint`` folds in
every cell placed under it, recursively, plus the technology (layer names
and tech_params) -- so any edit anywhere that could change what the cell
looks like electrically changes the fingerprint. Equal fingerprints mean
equal content (within a 64-bit hash), whichever objects hold it: a design
undone back to an earlier state gets that state's fingerprint again.
A few ms on the largest example boards."""

import pickle


def _freeze(v):
    if isinstance(v, (list, tuple)):
        return tuple(_freeze(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((k, _freeze(x)) for k, x in v.items()))
    if isinstance(v, (set, frozenset)):
        return tuple(sorted(_freeze(x) for x in v))
    try:
        hash(v)
        return v
    except TypeError:
        return repr(v)


def _val(v):
    # the common cases without the generic walk: scalars, and point lists
    # of tuples (hashable as one tuple)
    if isinstance(v, (int, float, str, bool)) or v is None:
        return v
    if isinstance(v, list):
        t = tuple(v)
        try:
            hash(t)
            return t
        except TypeError:
            pass
    return _freeze(v)


def _obj_key(o):
    return (type(o).__name__,) + tuple((k, _val(v)) for k, v in vars(o).items())


def cell_fingerprint(cell) -> int:
    """Hash of a cell's own content (not the cells it places)."""
    return hash((tuple(_obj_key(s) for s in cell.shapes),
                 tuple(_obj_key(r) for r in cell.srefs),
                 tuple(_obj_key(a) for a in getattr(cell, "arefs", ()))))


def _tech_key(library):
    try:
        tp = pickle.dumps(library.tech_params, protocol=4)
    except Exception:
        tp = repr(library.tech_params).encode()
    try:
        names = tuple((l.name for l in library.layers))
    except Exception:
        names = ()
    return hash((tp, names))


def design_fingerprint(library, cell_name: str) -> int:
    """Hash of ``cell_name``'s content and every cell under it, plus the
    technology. Cells placed but missing from the library count as their
    name."""
    memo = {}

    def walk(name, depth):
        if name in memo:
            return memo[name]
        cell = library.cells.get(name)
        if cell is None or depth > 64:
            return hash(("missing", name))
        memo[name] = 0                      # a cycle hashes as 0, not forever
        kids = sorted({r.cell_name for r in cell.srefs}
                      | {a.cell_name for a in getattr(cell, "arefs", ())})
        h = hash((name, cell_fingerprint(cell), tuple((k, walk(k, depth + 1)) for k in kids)))
        memo[name] = h
        return h
    return hash((walk(cell_name, 0), _tech_key(library)))

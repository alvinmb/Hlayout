# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Leftovers: the pieces a deleted wire bond or crossover leaves behind.

Deleting a bond wire or a crossover bridge on its own (Delete Selected,
a script, an undo of part of a route) leaves the bits that only existed
for it:

  * bond balls -- the end discs on a bond layer with no bond wire ending
    on them;
  * bond fingers / jumper lands -- small unpinned copper on a routing
    layer that no bond lands on and no other copper on its layer touches;
  * crossover contacts -- a 2nd-conductor square with no 2nd-conductor
    track touching it, and the 1st-conductor square under it;
  * crossover dielectric strips -- a narrow strip on the dielectric layer
    with no 2nd-conductor copper over it.

find_leftovers() lists them, remove_leftovers() takes them out (only near
``near`` when given -- what Delete Selected uses for the area round what
it just deleted). Only the cell's own shapes are looked at; nothing in a
placed part is touched, and nothing with a pin number goes.
"""

from __future__ import annotations

from typing import Optional

from ..core.maskops import shape_to_shapely
from ..core.shapes import Path, Polygon, Rectangle

#: largest contact square / land (um) counted as a crossover contact
MAX_CONTACT = 800.0


def _layers(library):
    from ..io.freecadio import all_bond_layers
    from ..io.techfile import dielectric_layer_number, load_route_rules
    rr = load_route_rules(library)
    la, lb = int(rr.get("layer_a", -1)), int(rr.get("layer_b", -1))
    try:
        diel = int(dielectric_layer_number(library))
    except Exception:
        diel = -1
    return la, lb, diel, all_bond_layers(library)


def _geom(sh):
    try:
        g = shape_to_shapely(sh)
    except Exception:
        return None
    return None if g is None or g.is_empty else g


def _inside(sh, p, tol=1.0):
    x0, y0, x1, y1 = sh.bbox()
    return x0 - tol <= p[0] <= x1 + tol and y0 - tol <= p[1] <= y1 + tol


def find_leftovers(library, cell_name: str, near=None) -> dict:
    """{"balls", "fingers", "contacts", "strips"}: lists of the cell's own
    shapes that are leftovers (see the module docstring). ``near`` (a
    shapely geometry, DBU) limits the search to shapes touching it."""
    from .fanout import FINGER_MAX_AREA
    from .hybridroute import is_strip
    cell = library.cells[cell_name]
    la, lb, diel, bond_layers = _layers(library)
    route = {l for l in (la, lb) if l >= 0}
    shapes = list(cell.shapes)

    def close(sh):
        if near is None:
            return True
        g = _geom(sh)
        return g is not None and g.distance(near) <= 1.0

    bond_ends = [tuple(p) for s in shapes
                 if isinstance(s, Path) and s.layer in bond_layers and len(s.points) >= 2
                 for p in (s.points[0], s.points[-1])]
    out = {"balls": [], "fingers": [], "contacts": [], "strips": []}

    # bond balls with no wire
    for s in shapes:
        if s.layer in bond_layers and isinstance(s, (Polygon, Rectangle)) \
                and not getattr(s, "pin", "") and close(s) \
                and not any(_inside(s, e) for e in bond_ends):
            out["balls"].append(s)

    # copper on each route layer, for "does anything else touch it"
    by_layer = {}
    for s in shapes:
        if s.layer in route:
            g = _geom(s)
            if g is not None:
                by_layer.setdefault(s.layer, []).append((s, g))

    def touched(s, g, layer, skip=()):
        return any(o is not s and o not in skip and h.distance(g) <= 1.0
                   for o, h in by_layer.get(layer, ()))

    # contact pairs first (a COND2 square, the COND1 square under it)
    taken = set()
    if lb >= 0 and la >= 0:
        for s in shapes:
            if s.layer != lb or not isinstance(s, (Polygon, Rectangle)) \
                    or getattr(s, "pin", "") or not close(s):
                continue
            x0, y0, x1, y1 = s.bbox()
            if x1 - x0 > MAX_CONTACT or y1 - y0 > MAX_CONTACT:
                continue
            g = _geom(s)
            if g is None or touched(s, g, lb):
                continue
            under = [o for o in shapes if o.layer == la and isinstance(o, (Polygon, Rectangle))
                     and not getattr(o, "pin", "") and tuple(o.bbox()) == tuple(s.bbox())]
            if any(any(_inside(o, e) for e in bond_ends) for o in under):
                continue                      # a jumper land, not a contact
            out["contacts"] += [s] + under
            taken.update(id(o) for o in [s] + under)

    # bond fingers / lands with no bond and nothing else on them
    for s in shapes:
        if id(s) in taken or s.layer not in route or getattr(s, "pin", "") \
                or not isinstance(s, (Polygon, Rectangle)) or not close(s):
            continue
        x0, y0, x1, y1 = s.bbox()
        if (x1 - x0) * (y1 - y0) > FINGER_MAX_AREA:
            continue
        if any(_inside(s, e) for e in bond_ends):
            continue
        g = _geom(s)
        if g is None or touched(s, g, s.layer):
            continue
        # a lone square on both route layers is a via / contact, handled above
        out["fingers"].append(s)

    # dielectric strips with no 2nd conductor over them
    if diel >= 0 and lb >= 0:
        cond2 = [g for o, g in by_layer.get(lb, ()) if id(o) not in taken]
        for s in shapes:
            if s.layer != diel or not close(s):
                continue
            g = _geom(s)
            if g is not None and is_strip(g) and not any(h.intersects(g) for h in cond2):
                out["strips"].append(s)
    return out


def remove_leftovers(library, cell_name: str, near=None) -> dict:
    """Take the leftovers out of the cell (no undo step of its own: the
    caller checkpoints). Returns {kind: count}."""
    found = find_leftovers(library, cell_name, near=near)
    doomed = {id(s) for v in found.values() for s in v}
    if doomed:
        cell = library.cells[cell_name]
        cell.shapes[:] = [s for s in cell.shapes if id(s) not in doomed]
    return {k: len(v) for k, v in found.items()}


def leftovers_text(counts: dict) -> str:
    parts = [f"{n} {k[:-1] if n == 1 else k}" for k, n in counts.items() if n]
    return ", ".join(parts) if parts else "no leftovers"

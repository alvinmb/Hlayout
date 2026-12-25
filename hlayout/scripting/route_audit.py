# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Routing audit: chip-and-wire faults that DRC's width / space / bond-length
rules don't see.

* BOND OVER PART -- a wire bond (die bond or jumper) that flies over a part
  it doesn't belong to: a chip part's body or terminations, a printed
  resistor (ink and terminations) or another die.
* DIE BOND OVER COPPER -- only with ``bond_over_copper=True``: a die bond
  that crosses copper on the route conductors other than its own finger.
  Tracks may run under a die-to-conductor bond, so this is no fault; the
  list is for a process that doesn't allow it.
* LONG DIE BOND -- a die bond longer than ``max_die_bond`` (um, default
  2000): the finger has drifted away from the die.
* DEAD END -- a track end that lands on nothing: no pad, land, finger or
  other copper under it.

audit(session, cell_name) -> [{"kind", "message", "at", "box"}], the same
shape as the schematic check's list, so the GUI can step through it.
"""
import math
from typing import Optional

from ..core.hierarchy import sref_transform
from ..core.shapes import Path


def _pts(sh):
    pts = getattr(sh, "points", None)
    if pts is None:
        b = sh.bbox()
        pts = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]
    return [tuple(map(float, p)) for p in pts]


def _box_of(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _cells_in(lib, sref):
    """(cell, point transform to the top cell, depth) of a placed part's cell
    and every cell nested in it: a die may sit inside a wrapper cell (a
    2N2219 part holding a 2N3906 die), its bond pads one deeper again."""
    todo = [(sref, lambda p: p, 0)]
    while todo:
        r, outer, depth = todo.pop()
        cl = lib.cells.get(r.cell_name)
        if cl is None or depth > 16:
            continue
        g = (lambda f, o: lambda p: o(f(p)))(sref_transform(r), outer)
        yield cl, g, depth
        todo += [(q, g, depth + 1) for q in cl.srefs]


def audit(session, cell_name: Optional[str] = None, max_die_bond: float = 2000.0,
          part_margin: float = 0.0, bond_over_copper: bool = False) -> list:
    """See the module doc. ``part_margin`` (um) grows each part's outline."""
    from shapely.geometry import LineString, Point, Polygon, box
    from shapely.strtree import STRtree

    lib = session.library
    name = cell_name or session.current_cell_name
    cell = lib.get_cell(name)
    la, lb = session._route_layers()
    route_layers = {la, lb}
    blay = 59
    try:
        from ..io.techfile import load_bond_rules
        br = load_bond_rules(lib)
        blay = int(br.get("layer", blay))
        die_layers = set(int(x) for x in (br.get("die_pad_layers") or []))
    except Exception:
        die_layers = set()
    boundary = None
    try:
        from ..io.techfile import load_route_rules
        boundary = int(load_route_rules(lib).get("boundary_layer", -1))
    except Exception:
        pass

    def geom(sh):
        if isinstance(sh, Path):
            w = float(getattr(sh, "width", 0) or 0)
            ls = LineString(_pts(sh)) if len(sh.points) > 1 else Point(_pts(sh)[0])
            return ls.buffer(max(w, 1.0) / 2.0, cap_style=2, join_style=2)
        p = _pts(sh)
        g = Polygon(p) if len(p) >= 3 else Point(p[0]).buffer(1.0)
        return g if g.is_valid else g.buffer(0)

    # copper on the route conductors: the cell's own, then every part's pads
    copper = []                      # (geometry, owner ref or None)
    for sh in cell.shapes:
        if sh.layer in route_layers:
            copper.append((geom(sh), None))
    parts = []                       # (ref, outline, is_die)
    die_pads = []                    # (Point, ref)
    for r in cell.srefs:
        cl = lib.cells.get(r.cell_name)
        if cl is None or not r.label:
            continue
        pts = []
        is_die = False
        for sub, g, depth in _cells_in(lib, r):
            for sh in sub.shapes:
                if boundary is not None and sh.layer == boundary:
                    continue
                wp = [g(p) for p in _pts(sh)]
                if sh.layer in route_layers:
                    copper.append((Polygon(wp).buffer(0) if len(wp) >= 3 else Point(wp[0]), r.label))
                pts += wp
            # a die's bond pad: a cell of its own on the die-pad layer
            if depth and not sub.srefs and any(sh.layer in die_layers for sh in sub.shapes):
                is_die = True
                die_pads.append((Point(g((0.0, 0.0))), r.label))
        if not pts:
            continue
        x0, y0, x1, y1 = _box_of(pts)
        if (x1 - x0) * (y1 - y0) > 0.25 * max(1.0, _cell_area(cell)):
            continue                 # the package / substrate, not a part
        parts.append((r.label, box(x0 - part_margin, y0 - part_margin,
                                   x1 + part_margin, y1 + part_margin), is_die))
    # the parts as the router sees them (body plus terminations, the dies'
    # outlines) -- not the drawn keep-out layers round a printed resistor
    try:
        from .hybridroute import export_design
        from .shape_router import _comp_keepoff_rect, _die_rect
        design, mapping = export_design(session, name, layers=1)
        ox, oy = mapping["origin"]
        exact = []
        for c in design.get("components") or []:
            r0 = _comp_keepoff_rect(c)
            exact.append((c.get("refdes"), box(r0[0] + ox - part_margin, r0[1] + oy - part_margin,
                                                r0[2] + ox + part_margin, r0[3] + oy + part_margin),
                          False))
        for dd in design.get("dies") or []:
            r0 = _die_rect(dd)
            exact.append((dd.get("refdes"), box(r0[0] + ox - part_margin, r0[1] + oy - part_margin,
                                                 r0[2] + ox + part_margin, r0[3] + oy + part_margin),
                          True))
        if exact:
            parts = exact
    except Exception:
        pass
    cgeo = [g for g, _o in copper]
    ctree = STRtree(cgeo)
    out = []

    def add(kind, msg, at, bx):
        out.append({"kind": kind, "message": msg, "at": at, "box": bx})

    def touching(pt, tol=5.0):
        P = Point(pt)
        return [i for i in ctree.query(P.buffer(tol)) if cgeo[i].distance(P) <= tol]

    # -- the bonds
    for sh in cell.shapes:
        if sh.layer != blay or not isinstance(sh, Path) or len(sh.points) < 2:
            continue
        a, b = _pts(sh)[0], _pts(sh)[-1]
        seg = LineString([a, b])
        mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
        bx = _box_of([a, b])
        die_end = [ref for P, ref in die_pads if P.distance(Point(a)) < 60 or
                   P.distance(Point(b)) < 60]
        L = math.dist(a, b)
        what = f"die bond from {die_end[0]}" if die_end else "jumper"
        # parts the bond belongs to: the die it starts on, and a part whose
        # pad either end sits on
        own = set(die_end)
        for end in (a, b):
            for i in touching(end):
                if copper[i][1]:
                    own.add(copper[i][1])
        for ref, outline, _is_die in parts:
            if ref in own:
                continue
            if seg.intersects(outline):
                add("BOND OVER PART", f"{what} ({L / 1000:.2f} mm) flies over {ref}", mid, bx)
        if die_end:
            if L > max_die_bond:
                add("LONG DIE BOND", f"{what} is {L / 1000:.2f} mm (over "
                    f"{max_die_bond / 1000:.2f} mm): its finger has drifted from the die", mid, bx)
            ends = set(touching(a)) | set(touching(b))
            for i in (ctree.query(seg) if bond_over_copper else ()):
                if i in ends or copper[i][1] in own:
                    continue
                if seg.intersects(cgeo[i]) and not cgeo[i].contains(Point(a)) \
                        and not cgeo[i].contains(Point(b)):
                    add("DIE BOND OVER COPPER", f"{what} ({L / 1000:.2f} mm) crosses copper "
                        f"on the route conductor", mid, bx)
                    break
    # -- dead-end tracks: an end that lands on nothing else
    bond_ends = [Point(p) for sh in cell.shapes
                 if sh.layer == blay and isinstance(sh, Path) and len(sh.points) >= 2
                 for p in (_pts(sh)[0], _pts(sh)[-1])]
    idx = 0
    for sh in cell.shapes:
        if sh.layer not in route_layers:
            continue
        me = idx
        idx += 1
        if not isinstance(sh, Path) or len(sh.points) < 2 or getattr(sh, "pin", ""):
            continue
        for end in (_pts(sh)[0], _pts(sh)[-1]):
            others = [i for i in touching(end, tol=1.0) if i != me]
            if others:
                continue
            if any(P.distance(Point(end)) <= float(sh.width) for P in bond_ends):
                continue
            add("DEAD END", "a track ends on nothing (no pad, land, finger or track)",
                end, (end[0] - 300, end[1] - 300, end[0] + 300, end[1] + 300))
    return out


def _cell_area(cell) -> float:
    try:
        b = cell.bbox()
        return (b[2] - b[0]) * (b[3] - b[1])
    except Exception:
        return 0.0

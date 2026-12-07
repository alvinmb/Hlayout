# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Crossovers drawn by hand: take a track over another one.

Create > 2nd Conductor Crossover (CROSSOVER) and Create > Wire Bond Jumper
(CROSSOVER bond=1): click a point on a track on one side of what it has to
cross, then a point on the same net on the other side. The track between
the two is cut out (as Rip Up does) and the two cut ends are joined over the
top:

  * 2nd conductor: a COND2 bridge, the track's width, straight from end to
    end, with a contact square on both conductors at each end. With local
    crossovers (no full dielectric sheet) a printed dielectric strip goes
    under the bridge -- the Autoroute crossover sizes: track + 2 x side
    wide, stopping gap short of each contact, which stays bare. With a full
    dielectric sheet the ends are vias instead (pad + window) and the sheet
    is regenerated.
  * wire bond: a jumper land on the 1st conductor at each end (the
    Autoroute bond-finger size, at least the track width) and a wire bond
    between them, within the Wire Bonds tab's length rules and crossing no
    other bond.

New copper keeps the clearance (Autoroute rules tightened by the DRC) from
every other net on its layer, and no two nets may join; otherwise nothing
changes and the reason is reported. One undo step.

Edit > Delete Crossover / Jumper (DELXOVER) takes one out again: a COND2
bridge with its contacts and dielectric strip, or a jumper bond with its
lands. The track is left open at the two ends -- the connection is an SLI
again, to route or cross another way.
"""

import math
from typing import Optional

from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from ..core.errors import LayoutError
from ..core.maskops import shape_to_shapely
from ..core.shapes import Path, Polygon, Rectangle

#: a contact / land bigger than this (um across) is not a crossover's
MAX_LAND = 1000.0


def _rules(session):
    from .hybridroute import load_settings
    R = session._rules_with_drc(session.freerouting_rules())
    H = load_settings(session.library)
    return R, H


def _track_width_at(cell, layers, pt, tol):
    best = None
    p = Point(pt)
    for sh in cell.shapes:
        if isinstance(sh, Path) and sh.layer in layers and not getattr(sh, "pin", ""):
            g = shape_to_shapely(sh)
            if g is None:
                continue
            d = g.distance(p)
            if d <= tol + 1 and (best is None or d < best[0]):
                best = (d, float(sh.width), sh.layer)
    return best


def _foreign(session, name, ends):
    """{layer: geometry} of every other net's copper, taken after the cut and
    before anything new is drawn: what is not joined to either cut end."""
    tr = session.net_tracer(cell_name=name)
    mine = {tr.dsu.find(j) for j in (tr.node_at(e[0], e[1], tol=2.0) for e in ends)
            if j is not None}
    out = {}
    for k, (lay, g) in enumerate(tr.nodes):
        if tr.dsu.find(k) not in mine:
            out.setdefault(lay, []).append(g)
    return {lay: unary_union(gs) for lay, gs in out.items()}


def _check(session, name, foreign, new_shapes, clearance, before_shorts):
    """LayoutError when the new copper joins two nets or comes within the
    clearance of another net's copper on its own layer."""
    new_shorts = [x for x in session.find_shorts(cell_name=name)
                  if frozenset(x["nets"]) not in before_shorts]
    if new_shorts:
        raise LayoutError("that would join " + " and ".join(sorted(new_shorts[0]["nets"])))
    for sh in new_shapes:
        g = shape_to_shapely(sh)
        other = foreign.get(sh.layer)
        if g is None or other is None or other.is_empty:
            continue
        d = g.distance(other)
        if d < clearance - 0.5:
            x0, y0, x1, y1 = sh.bbox()
            raise LayoutError(
                f"{d / 1000:.2f} mm from another net's copper at ({(x0 + x1) / 2000:.2f}, "
                f"{(y0 + y1) / 2000:.2f}) mm on layer {sh.layer} -- the clearance is "
                f"{clearance / 1000:.2f} mm; pick the two points further from it")


def _open_ends(session, name, a, b, la, tol) -> dict:
    """``a`` and ``b`` on copper of one net that is not joined (an SLI):
    {"a", "b", "length": 0} as rip_up() gives; LayoutError otherwise."""
    from ..io.techfile import load_net_names
    tr = session.net_tracer(cell_name=name)
    t_ = max(float(tol), 2.0)
    na, nb = tr.node_at(a[0], a[1], tol=t_), tr.node_at(b[0], b[1], tol=t_)
    if na is None or nb is None:
        raise LayoutError("click two points on copper of one net -- on a track either side "
                          "of what it has to cross, or at the two ends of an SLI")
    if tr.dsu.find(na) == tr.dsu.find(nb):
        raise LayoutError("no single track joins the two points, and they are already "
                          "connected another way -- click two points on one track")
    names = load_net_names(session.library)
    nets, labels = [], []
    for p in (a, b):
        t0 = tr.trace_point(p[0], p[1], tol=t_)
        if t0 is not None:
            t0.name_from(names)
            nets.append(set(t0.net_names))
            labels.append(t0.name)
    # one net in common is enough: a side may already be shorted to another
    # net elsewhere (that short is reported on its own; joining this piece
    # of the same net adds nothing to it)
    if len(nets) == 2 and nets[0] and nets[1] and not (nets[0] & nets[1]):
        raise LayoutError(f"the two points are on different nets ({labels[0]}, {labels[1]}) -- "
                          "a crossover joins two pieces of one net")
    return {"a": (float(a[0]), float(a[1]), la), "b": (float(b[0]), float(b[1]), la),
            "length": 0}


def add_crossover(session, a, b, kind: str = "cond2", cell_name: Optional[str] = None,
                  tol: float = 0.0) -> dict:
    """Cut the track between ``a`` and ``b`` (two points on one net) and
    join the cut ends over the top: ``kind`` "cond2" (a 2nd-conductor
    bridge) or "bond" (a wire-bond jumper). One undo step. Returns
    {"kind", "a", "b", "net", "length", "cut"}."""
    from ..core.ripup import rip_up
    from ..io.techfile import dielectric_layer_number
    kind = str(kind).lower()
    if kind not in ("cond2", "bond"):
        raise LayoutError("kind is cond2 or bond")
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    cell = session.library.get_cell(name)
    la, lb = session._route_layers()
    R, H = _rules(session)
    clr = float(R.get("clearance", 100) or 100)
    tw = _track_width_at(cell, (la, lb), a, tol) or _track_width_at(cell, (la, lb), b, tol)
    if tw is not None:
        w = tw[1]
    else:                    # pad to pad (an SLI): the net's signal width
        w = float(R.get("signal_width", 300) or 300)
    diel = dielectric_layer_number(session.library)
    full = diel >= 0 and session._has_full_dielectric(cell, diel)
    if kind == "cond2" and diel < 0:
        raise LayoutError("a 2nd-conductor crossover needs a dielectric layer (Setup > "
                          "Technology Properties) -- use a wire-bond jumper")
    net = None
    try:
        from ..io.techfile import load_net_names
        t0 = session.net_tracer(cell_name=name).trace_point(a[0], a[1], tol=tol)
        if t0 is not None:
            t0.name_from(load_net_names(session.library))
            net = t0.name if t0.name not in (None, "unnamed") else None
    except Exception:
        pass
    before = {frozenset(x["nets"]) for x in session.find_shorts(cell_name=name)}
    keep_shapes, keep_srefs = list(cell.shapes), list(cell.srefs)
    snap = [(sh, dict(sh.__dict__)) for sh in cell.shapes]
    out = {"kind": kind, "net": net}

    def undo_all():
        for sh, d in snap:
            sh.__dict__.clear()
            sh.__dict__.update(d)
        cell.shapes[:] = keep_shapes
        cell.srefs[:] = keep_srefs

    with session._batch():
        cut = rip_up(session.library, cell, (la, lb), a, b, tol=tol)
        if cut is None:
            # no track between them: two pieces of copper of one net not
            # joined yet (an SLI -- a pad, a die's attach pad, a track end):
            # the crossover makes the connection
            cut = _open_ends(session, name, a, b, la, tol)
        pa = (int(round(cut["a"][0])), int(round(cut["a"][1])))
        pb = (int(round(cut["b"][0])), int(round(cut["b"][1])))
        span = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
        foreign = _foreign(session, name, (pa, pb))
        new = []

        def sq(layer, c, s, datatype=0):
            h = s / 2.0
            r = cell.add_rectangle(layer, round(c[0] - h), round(c[1] - h),
                                   round(c[0] + h), round(c[1] + h))
            if datatype:
                r.datatype = datatype
            return r
        try:
            if kind == "cond2":
                if full:
                    vs = session.via_spec(False, R)
                    vp = float(vs["pad"])
                    for e in (pa, pb):
                        new += [sq(la, e, vp), sq(lb, e, vp)]
                        if vs["window"]:
                            sq(diel, e, vs["window"])
                else:
                    vp = float(H.get("xo_contact") or 0) or w
                    side = float(H.get("xo_diel_side") or 300)
                    gap = float(H.get("xo_diel_gap") or 300)
                    if span <= vp + 2 * gap:
                        raise LayoutError(
                            f"the two points are {span / 1000:.2f} mm apart: a crossover needs "
                            f"more than {(vp + 2 * gap) / 1000:.2f} mm (contacts + dielectric "
                            "gaps) -- pick them further apart")
                    for e in (pa, pb):
                        new += [sq(la, e, vp), sq(lb, e, vp)]
                    from .hybridroute import ortho_strip
                    fill = session.DIELECTRIC_FILL_DATATYPE
                    poly = ortho_strip([pa, pb], w + 2 * side, gap, vp)
                    if poly is not None:
                        cell.add_polygon(diel, poly, datatype=fill)
                    else:                                   # a slanted bridge
                        d = vp / 2.0 + gap
                        ux, uy = (pb[0] - pa[0]) / span, (pb[1] - pa[1]) / span
                        s0 = (round(pa[0] + ux * d), round(pa[1] + uy * d))
                        s1 = (round(pb[0] - ux * d), round(pb[1] - uy * d))
                        cell.add_path(diel, [s0, s1], int(round(w + 2 * side)), cap="flush",
                                      datatype=fill)
                new.append(cell.add_path(lb, [pa, pb], int(round(w)), cap="round"))
                if full:
                    try:
                        session.generate_dielectric(cell_name=name)
                    except Exception:
                        pass
            else:
                from ..io.techfile import load_bond_rules
                br = load_bond_rules(session.library)
                lo, hi = float(br["min_length"]), float(br["max_length"])
                if span < lo or (hi and span > hi):
                    raise LayoutError(
                        f"the two points are {span / 1000:.2f} mm apart: a wire bond spans "
                        f"{lo / 1000:.2f} to {hi / 1000:.2f} mm (Wire Bonds tab) -- pick them "
                        "within that")
                land = max(w, float(R.get("bond_finger", 400) or 400))
                new += [sq(int(cut["a"][2]), pa, land), sq(int(cut["b"][2]), pb, land)]
                session.wire_bond([pa, pb], cell_name=name)
            _check(session, name, foreign, new, clr, before)
        except LayoutError:
            undo_all()
            raise
        out.update(a=pa, b=pb, length=round(span), cut=round(cut.get("length", 0)))
    session._notify()
    return out


def _small_land(sh, layers):
    if not isinstance(sh, (Rectangle, Polygon)) or sh.layer not in layers \
            or getattr(sh, "pin", ""):
        return False
    x0, y0, x1, y1 = sh.bbox()
    return x1 - x0 <= MAX_LAND and y1 - y0 <= MAX_LAND


def _at(sh, p, tol=2.0):
    x0, y0, x1, y1 = sh.bbox()
    return abs((x0 + x1) / 2 - p[0]) <= tol and abs((y0 + y1) / 2 - p[1]) <= tol


def delete_crossover(session, at, cell_name: Optional[str] = None, tol: float = 100.0) -> dict:
    """Take out the crossover or wire-bond jumper nearest ``at``: a COND2
    bridge with its contact squares (both conductors) and its dielectric
    strip, or a bond between two lands (no die pad at either end) with its
    lands. One undo step. Returns {"kind", "a", "b", "removed"}."""
    from ..io.techfile import dielectric_layer_number, load_bond_rules
    from .fanout import die_pads, _xf
    from .hybridroute import is_strip
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    cell = session.library.get_cell(name)
    la, lb = session._route_layers()
    p = Point(float(at[0]), float(at[1]))
    br = load_bond_rules(session.library)
    blay = int(br.get("layer", -1))
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    die_pts = []
    for r in cell.srefs:
        if r.label and pad_layers:
            f = _xf(r)
            die_pts += [f(v) for v in die_pads(session.library, r.cell_name, pad_layers).values()]

    def on_die(q):
        return any(abs(q[0] - x) <= 2 and abs(q[1] - y) <= 2 for x, y in die_pts)
    cands = []
    for sh in cell.shapes:
        if not isinstance(sh, Path) or len(sh.points) < 2 or getattr(sh, "pin", ""):
            continue
        if sh.layer == lb:
            kind = "cond2"
        elif sh.layer == blay and len(sh.points) == 2 \
                and not on_die(sh.points[0]) and not on_die(sh.points[1]):
            kind = "bond"
        else:
            continue
        g = shape_to_shapely(sh) if sh.layer != blay else LineString(sh.points)
        if g is None:
            continue
        d = g.distance(p)
        if d <= tol:
            cands.append((d, kind, sh))
    if not cands:
        raise LayoutError("no 2nd-conductor crossover or wire-bond jumper there -- click "
                          "on its bridge or its bond wire")
    _d, kind, sh = min(cands, key=lambda t: t[0])
    ends = [tuple(sh.points[0]), tuple(sh.points[-1])]
    doomed = {id(sh)}
    with session._batch():
        if kind == "cond2":
            others = [o for o in cell.shapes if o.layer == lb and id(o) not in doomed
                      and isinstance(o, Path)]
            for o in cell.shapes:
                if _small_land(o, (la, lb)) and any(_at(o, e) for e in ends):
                    # a contact still shared with another COND2 track stays
                    if o.layer == lb and any(
                            shape_to_shapely(t).distance(shape_to_shapely(o)) <= 1
                            for t in others if shape_to_shapely(t) is not None):
                        continue
                    doomed.add(id(o))
            diel = dielectric_layer_number(session.library)
            fill = session.DIELECTRIC_FILL_DATATYPE
            bg = shape_to_shapely(sh)
            if diel >= 0 and bg is not None:
                for o in cell.shapes:
                    if o.layer == diel and getattr(o, "datatype", 0) == fill:
                        g = shape_to_shapely(o)
                        if is_strip(g) and g.intersects(bg) and not any(
                                    shape_to_shapely(t).intersects(g) for t in others
                                    if shape_to_shapely(t) is not None):
                            doomed.add(id(o))
        else:
            bonds = [o for o in cell.shapes if isinstance(o, Path) and o.layer == blay
                     and id(o) not in doomed]
            for o in cell.shapes:
                if o.layer == blay and not isinstance(o, Path) and any(_at(o, e) for e in ends):
                    doomed.add(id(o))                       # its end balls
                elif _small_land(o, (la, lb)):
                    x0, y0, x1, y1 = o.bbox()
                    inside = lambda q: x0 - 1 <= q[0] <= x1 + 1 and y0 - 1 <= q[1] <= y1 + 1
                    if any(inside(e) for e in ends) and not any(
                            inside(q) for b in bonds for q in b.points):
                        doomed.add(id(o))
        n = len(doomed)
        cell.shapes[:] = [o for o in cell.shapes if id(o) not in doomed]
    session._notify()
    return {"kind": kind, "a": ends[0], "b": ends[1], "removed": n}

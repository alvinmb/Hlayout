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


def _snap_onto_copper(session, cell, layer, p, size):
    """Where a contact / land ``size`` across should go for a click at
    ``p`` on ``layer``'s copper: on a track (the cell's own Paths), its
    centre line -- its end, when the click is that close to it; on a pad
    or other copper, the nearest place the square lies wholly on it (the
    pad's centre when the square is bigger than the pad)."""
    px, py = float(p[0]), float(p[1])
    best = None
    for sh in cell.shapes:
        if not isinstance(sh, Path) or sh.layer != layer or getattr(sh, "pin", "") \
                or len(sh.points) < 2:
            continue
        r = sh.width / 2.0
        pts = [(float(x), float(y)) for x, y in sh.points]
        for i in range(1, len(pts)):
            (x0, y0), (x1, y1) = pts[i - 1], pts[i]
            dx, dy = x1 - x0, y1 - y0
            L2 = dx * dx + dy * dy
            u = 0.0 if L2 <= 0 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
            q = (x0 + u * dx, y0 + u * dy)
            d = math.hypot(px - q[0], py - q[1])
            if d <= r + 1 and (best is None or d < best[0]):
                best = (d, q, pts, r)
    if best is not None:
        _d, q, pts, r = best
        for e in (pts[0], pts[-1]):
            if math.hypot(q[0] - e[0], q[1] - e[1]) <= size / 2.0 + r:
                return e                       # at the track's end: on it
        return q
    try:
        from ..core.maskops import layer_to_shapely_flattened
        geom = layer_to_shapely_flattened(session.library, cell, layer)
    except Exception:
        return (px, py)
    pt = Point(px, py)
    piece = next((g for g in getattr(geom, "geoms", [geom]) if g.buffer(1).contains(pt)), None)
    if piece is None:
        return (px, py)
    h = size / 2.0
    core = piece.buffer(-h, join_style="mitre")
    if core.is_empty:                          # smaller than the square: its centre
        c = piece.centroid
        return (c.x, c.y)
    if core.buffer(0.5).contains(pt):
        return (px, py)
    from shapely.ops import nearest_points
    q = nearest_points(core, pt)[0]
    return (q.x, q.y)


def align_contacts(session, cell_name: Optional[str] = None, dry_run: bool = False,
                   max_shift: Optional[float] = None) -> dict:
    """Centre every crossover contact / via (a small square on both
    conductors) on the tracks that end on it, so no thin step of copper is
    left where a square sits a few um out of line with its track.

    A track arriving along Y fixes the contact's X, one along X fixes its
    Y; the bridge (2nd conductor) decides where both do. The squares (and a
    via window under them) move there and each track end slides along its
    own line onto the new centre -- nothing bends. A 1st-conductor track
    arriving in line with the bridge but a little to one side has its last
    leg slid across onto the bridge's line when the leg before it is square
    to it (that leg just gets a little longer or shorter), and only when
    the moved copper keeps its distance from everything else. Anything
    else (a slanted end, two tracks that disagree, a move over
    ``max_shift`` -- default a quarter of the square) is left and listed.
    One undo step. Returns {"aligned": [(x, y, dx, dy)], "left": [(x, y, why)]}."""
    from ..io.techfile import dielectric_layer_number
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    cell = session.library.get_cell(name)
    la, lb = session._route_layers()
    diel = dielectric_layer_number(session.library)
    try:
        R, _H = _rules(session)
        clr = float(R.get("clearance", 300) or 300)
    except Exception:
        clr = 300.0
    aligned, left, moves = [], [], []
    paths = [s for s in cell.shapes if isinstance(s, Path) and s.layer in (la, lb)
             and not getattr(s, "pin", "") and len(s.points) >= 2]
    squares = {}
    for s in cell.shapes:
        if _small_land(s, (la, lb)) and isinstance(s, Rectangle):
            squares.setdefault(tuple(s.bbox()), []).append(s)

    def axis(e, n):
        return "y" if e[0] == n[0] else ("x" if e[1] == n[1] else None)

    def slide_ok(pth, idx, d, sq):
        """Can ``pth``'s end leg (at ``idx``) slide sideways by ``d``
        ((dx, dy), across the leg)? The leg before it must be square to it,
        nothing else may join at that corner, and the moved leg must keep
        its distance from other copper on the layer."""
        pts = list(pth.points)
        if len(pts) < 3:
            return None
        k0, k1, k2 = (0, 1, 2) if idx == 0 else (-1, -2, -3)
        e, c, b = pts[k0], pts[k1], pts[k2]
        ax = axis(e, c)
        if ax is None or axis(c, b) is None or axis(c, b) == ax:
            return None
        ne, nc = (e[0] + d[0], e[1] + d[1]), (c[0] + d[0], c[1] + d[1])
        r = pth.width / 2.0
        own = {id(pth)} | {id(s) for s in sq}
        others = []
        for s in cell.shapes:
            if s.layer != pth.layer or id(s) in own:
                continue
            g = shape_to_shapely(s)
            if g is not None and not g.is_empty:
                others.append(g)
        # a T-join at the corner would come loose
        if any(g.distance(Point(c)) <= r + 1 for g in others):
            return None
        old = LineString([e, c]).buffer(r)
        newg = LineString([ne, nc]).buffer(r)
        for g in others:
            d_new, d_old = g.distance(newg), g.distance(old)
            if d_new < min(d_old, clr) - 0.5:
                return None
        pts[k0], pts[k1] = ne, nc
        return pts

    for bbox, sq in squares.items():
        if {s.layer for s in sq} != {la, lb}:
            continue                                    # not a contact pair
        x0, y0, x1, y1 = bbox
        cx, cy, hs = (x0 + x1) / 2.0, (y0 + y1) / 2.0, (x1 - x0) / 2.0
        ends = []
        for pth in paths:
            for idx, nb in ((0, 1), (-1, -2)):
                e = pth.points[idx]
                if x0 - 1 <= e[0] <= x1 + 1 and y0 - 1 <= e[1] <= y1 + 1:
                    ends.append((pth, idx, pth.points[nb]))
        if not ends:
            continue
        # a track that runs past the centre and doubles back onto it (drawn
        # by hand) pokes out of the square: its last, folded-back leg goes
        folds = []
        for pth, idx, _n in ends:
            pts = pth.points
            if len(pts) >= 3:
                k0, k1, k2 = (0, 1, 2) if idx == 0 else (-1, -2, -3)
                e, c, b = pts[k0], pts[k1], pts[k2]
                v1, v2 = (c[0] - e[0], c[1] - e[1]), (b[0] - c[0], b[1] - c[1])
                if v1[0] * v2[1] - v1[1] * v2[0] == 0 and v1[0] * v2[0] + v1[1] * v2[1] < 0:
                    folds.append((pth, idx))
        ends = [(p_, i_, (p_.points[2] if i_ == 0 else p_.points[-3])
                 if (p_, i_) in folds else n_) for p_, i_, n_ in ends]
        why = None
        fix = {}                                        # axis -> coordinate
        # the bridge first: it decides
        for pth, idx, n in sorted(ends, key=lambda t: t[0].layer != lb):
            e = pth.points[idx]
            ax = axis(e, n)
            if ax is None:
                why = "a slanted track ends on it"
                break
            key, val = ("x", e[0]) if ax == "y" else ("y", e[1])
            if key not in fix:
                fix[key] = val
        if why:
            left.append((round(cx), round(cy), why))
            continue
        tx, ty = fix.get("x", cx), fix.get("y", cy)
        slides, end_moves = [], []
        for pth, idx, n in ends:
            e = pth.points[idx]
            ax = axis(e, n)
            off = (tx - e[0], 0.0) if ax == "y" else (0.0, ty - e[1])
            if abs(off[0]) > 0.5 or abs(off[1]) > 0.5:
                # out of line with the bridge: slide its last leg across
                lim0 = hs if max_shift is None else float(max_shift)   # still on the square
                big = max(abs(off[0]), abs(off[1])) > lim0
                pts = slide_ok(pth, idx, off, sq) if pth.layer == la and not big else None
                if pts is None:
                    why = ("a track in line with the bridge sits "
                           f"{max(abs(off[0]), abs(off[1])):.0f} um to one side and can't slide")
                    break
                slides.append((pth, idx, off))
            else:
                end_moves.append((pth, idx))
        dx, dy = tx - cx, ty - cy
        lim = hs / 2.0 if max_shift is None else float(max_shift)
        if why is None and max(abs(dx), abs(dy)) > lim:
            why = f"would move {max(abs(dx), abs(dy)):.0f} um"
        if why:
            left.append((round(cx), round(cy), why))
            continue
        if abs(dx) < 0.5 and abs(dy) < 0.5 and not slides and not folds and all(
                abs(p.points[i][0] - tx) < 0.5 and abs(p.points[i][1] - ty) < 0.5
                for p, i in end_moves):
            continue                                    # already true
        aligned.append((round(cx), round(cy), round(dx), round(dy)))
        moves.append((bbox, sq, (round(tx), round(ty)), end_moves, slides,
                      round(dx), round(dy), folds))
    if dry_run or not moves:
        return {"aligned": aligned, "left": left}
    with session._batch():
        for bbox, sq, tgt, end_moves, slides, dx, dy, folds in moves:
            for pth, idx in folds:
                pts = list(pth.points)
                del pts[1 if idx == 0 else -2]
                pth.points = pts
            cx, cy = (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0
            win = [s for s in cell.shapes if diel >= 0 and s.layer == diel
                   and isinstance(s, Rectangle) and _at(s, (cx, cy))]
            for s in sq + win:
                s.points = [(x + dx, y + dy) for x, y in s.points]
            for pth, idx, off in slides:
                pts = list(pth.points)
                k0, k1 = (0, 1) if idx == 0 else (-1, -2)
                pts[k1] = (round(pts[k1][0] + off[0]), round(pts[k1][1] + off[1]))
                pts[k0] = tgt
                pth.points = pts
            for pth, idx in end_moves:
                pts = list(pth.points)
                pts[idx] = tgt
                pth.points = pts
    session._notify()
    return {"aligned": aligned, "left": left}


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
            # the clicked points, snapped onto the copper there: a contact
            # centred on a click a little off a track's centre line, or
            # hanging over a pad's edge, leaves a thin step of copper
            s = max(w, float(H.get("xo_contact") or 0))
            for k in ("a", "b"):
                q = _snap_onto_copper(session, cell, la, cut[k][:2], s)
                cut[k] = (q[0], q[1], cut[k][2])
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
            # a contact is the square the bridge ends ON (not only one
            # centred on the end: a bridge drawn or nudged by hand can end
            # anywhere on its square)
            hw = float(getattr(sh, "width", 0) or 0) / 2.0

            def on_end(o):
                x0, y0, x1, y1 = o.bbox()
                return any(x0 - hw - 1 <= e[0] <= x1 + hw + 1 and y0 - hw - 1 <= e[1] <= y1 + hw + 1
                           for e in ends)
            kept = set()
            lands = [o for o in cell.shapes
                     if _small_land(o, (la, lb)) and (any(_at(o, e) for e in ends) or on_end(o))]
            for o in lands:
                # a contact still shared with another COND2 track stays
                if o.layer == lb and any(
                        shape_to_shapely(t).distance(shape_to_shapely(o)) <= 1
                        for t in others if shape_to_shapely(t) is not None):
                    kept.add(tuple(o.bbox()))
            for o in lands:
                # ... and so does the 1st-conductor square under a kept one
                if tuple(o.bbox()) not in kept:
                    doomed.add(id(o))
            diel = dielectric_layer_number(session.library)
            fill = session.DIELECTRIC_FILL_DATATYPE
            bg = shape_to_shapely(sh)
            if diel >= 0 and bg is not None:
                for o in cell.shapes:
                    if o.layer == diel:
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
        gone = shape_to_shapely(sh) if kind == "cond2" else LineString(sh.points)
        cell.shapes[:] = [o for o in cell.shapes if id(o) not in doomed]
        # safety net: anything else round it that only existed for it
        # (a contact square off the bridge's end, a strip, a ball, a land)
        try:
            from .orphans import remove_leftovers
            more = remove_leftovers(session.library, name, near=gone.buffer(5.0))
            n += sum(more.values())
        except Exception:
            pass
    session._notify()
    return {"kind": kind, "a": ends[0], "b": ends[1], "removed": n}

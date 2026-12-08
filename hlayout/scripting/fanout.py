# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fan out the bare dies: a bond finger on the substrate for each die pad
and a wire bond from the pad to it (Tools > Fan Out Die Bonds..., FANOUT,
Session.fan_out_die_bonds()).

Run it once Auto Place has fixed where the dies are and before routing.
For every placed die -- an instance with a ref-des whose cell has pads on
the Wire Bonds tab's die pad layers -- each pad that carries a design net
(every pad with ``all_pads``) gets:

  * a bond finger, ``finger_w`` wide along the die edge and ``finger_l``
    long pointing away from the die, on the finger conductor (the 1st, or
    the 2nd when the Freerouting rules put the fingers there), its inner
    end at least ``gap`` clear of the die (its attach pad included) -- out
    of the router's die keep-out (die_keepout plus the clearance), and with
    the Wire Bonds tab's track channel on, room for one track between them
    under the bond (finger_gap());
  * a wire bond from the die pad to the finger.

Fingers are grouped by the die side their pad is nearest, kept in the
pads' order along that side (so no two bonds cross), spaced ``finger_w +
spacing`` apart at least and centred on their pads; a side's row moves
further out until every bond leaves its pad within the bond departure
angle (45 degrees unless the routed design sets another) and is no
shorter than the Wire Bonds tab's minimum. A bond longer than the maximum
is left out and reported. Running it again on a die replaces the bonds
and fingers it drew. One undo step.
"""
import math
from typing import Optional

from ..core.errors import LayoutError
from ..core.shapes import Path, Polygon, Rectangle
from .autoplace_session import _body_bbox, _xf

DEFAULTS = {"finger_w": 250.0, "finger_l": 400.0, "spacing": 150.0, "gap": 250.0}
#: the largest copper polygon taken for a round finger (a 1 mm land)
FINGER_MAX_AREA = 1_000_000.0


def _unconnected(net):
    n = (net or "").lower()
    return not n or n.startswith("unconnected")


def die_pads(library, cell_name, pad_layers, _depth=0, _xform=None):
    """{pin: (x, y)} of a cell's numbered pads on the die pad layers, in
    the cell's coordinates ({} when it has none -- not a die). A pin on
    another layer (a zener's backside contact on the conductor) is not a
    bond pad."""
    from ..core.shapes import Polygon
    out = {}
    cell = library.cells.get(cell_name)
    if cell is None or not pad_layers or _depth > 16:
        return out
    layers = set(pad_layers)
    xf = _xform or (lambda p: p)

    def on_pad_layers(cn, depth=0):
        c = library.cells.get(cn)
        if c is None or depth > 16:
            return False
        return any(sh.layer in layers for sh in c.shapes) or any(
            on_pad_layers(r.cell_name, depth + 1) for r in c.srefs)

    for sh in cell.shapes:
        pin = getattr(sh, "pin", "")
        if pin and sh.layer in layers and isinstance(sh, (Rectangle, Polygon)):
            x0, y0, x1, y1 = sh.bbox()
            out.setdefault(str(pin), xf(((x0 + x1) / 2.0, (y0 + y1) / 2.0)))
    for r in cell.srefs:
        comp = (lambda f, g: (lambda p: f(g(p))))(xf, _xf(r))
        if getattr(r, "pin", ""):
            if on_pad_layers(r.cell_name):
                b = library.cell_bbox(r.cell_name)
                c = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) if b else (0.0, 0.0)
                out.setdefault(str(r.pin), comp(c))
        else:
            for k, v in die_pads(library, r.cell_name, pad_layers, _depth + 1, comp).items():
                out.setdefault(k, v)
    return out


def _place_row(items, pitch):
    """items: [(key, wanted)] sorted by wanted -> {key: position}, at least
    ``pitch`` apart, in order, centred on the wanted positions."""
    if not items:
        return {}
    pos = []
    for _k, want in items:
        pos.append(want if not pos else max(want, pos[-1] + pitch))
    shift = sum(w for _k, w in items) / len(items) - sum(pos) / len(pos)
    return {k: p + shift for (k, _w), p in zip(items, pos)}


def predict_fingers(body, pads, use, fw, fl, sp, gp, lo, tan_a):
    """Where fan_out() puts a die's fingers, in the die cell's coordinates:
    {pin: ((x, y) finger centre, (x0, y0, x1, y1) finger)} for the pads
    ``use`` of ``pads`` {pin: (x, y)} round ``body`` (the die and its attach
    pad). Auto Place uses it to size a die's footprint."""
    bx0, by0, bx1, by1 = body
    cx, cy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
    hx, hy = max((bx1 - bx0) / 2.0, 1.0), max((by1 - by0) / 2.0, 1.0)
    sides = {"L": [], "R": [], "B": [], "T": []}
    for p in use:
        x, y = pads[p]
        dx, dy = (x - cx) / hx, (y - cy) / hy
        if abs(dx) >= abs(dy):
            sides["R" if dx > 0 else "L"].append(p)
        else:
            sides["T" if dy > 0 else "B"].append(p)
    out = {}
    for side, pins in sides.items():
        if not pins:
            continue
        horiz = side in ("B", "T")          # fingers in a row along x
        along = (lambda p: pads[p][0]) if horiz else (lambda p: pads[p][1])
        out_sign = 1.0 if side in ("R", "T") else -1.0
        edge = {"L": bx0, "R": bx1, "B": by0, "T": by1}[side]
        perp = (lambda p: pads[p][1]) if horiz else (lambda p: pads[p][0])
        row = _place_row(sorted(((p, along(p)) for p in pins), key=lambda t: t[1]), fw + sp)
        # how far out the row's centre line must be
        d = abs(edge - (cy if horiz else cx)) + gp + fl / 2.0
        base = (cy if horiz else cx) + out_sign * d
        need = 0.0
        for p in pins:
            off = abs(row[p] - along(p))
            depth = max(off / tan_a, math.sqrt(max(0.0, lo * lo - off * off)))
            need = max(need, out_sign * (perp(p) + out_sign * depth - base))
        base += out_sign * max(0.0, need)
        for p in pins:
            if horiz:
                out[p] = ((row[p], base), (row[p] - fw / 2.0, base - fl / 2.0,
                                           row[p] + fw / 2.0, base + fl / 2.0))
            else:
                out[p] = ((base, row[p]), (base - fl / 2.0, row[p] - fw / 2.0,
                                           base + fl / 2.0, row[p] + fw / 2.0))
    return out


def _channel(session) -> bool:
    from ..io.techfile import load_bond_rules
    try:
        return bool(load_bond_rules(session.library).get("bond_channel"))
    except Exception:
        return False


def finger_gap(R, channel: bool = False) -> float:
    """How far a bond finger stays off its die (and the die's attach pad):
    never inside the router's die keep-out ring plus the clearance, which no
    track could reach; with ``channel`` (Wire Bonds tab: "track channel
    under bonds") also room for one track between die and finger -- three
    track widths, or the track and two clearances when the clearance is
    wider. ``R``: the Autoroute rules tightened by the DRC. (Op_amp bench,
    Auto Place re-run with each: 203 vs 205 of ~248 connections routed --
    no clear gain, so it is an option, off by default.)"""
    c = float(R.get("clearance", 100) or 100)
    gp = max(DEFAULTS["gap"], float(R.get("die_keepout", 200) or 0) + c + 50.0)
    if channel:
        w = float(R.get("signal_width", 300) or 300)
        gp = max(gp, 3.0 * w, w + 2.0 * c)
    return gp


def finger_size(br, shape=None, finger_w=None, finger_l=None, finger_d=None):
    """(shape, fw, fl) of the bond finger: a round finger is its diameter
    both ways. ``br`` the bond rules; the arguments override them."""
    shape = (shape or br.get("finger_shape") or "round").lower()
    if shape == "round":
        d = float(finger_d if finger_d is not None else br.get("finger_d", 150))
        return "round", d, d
    fw = float(finger_w if finger_w is not None else br.get("finger_w", DEFAULTS["finger_w"]))
    fl = float(finger_l if finger_l is not None else br.get("finger_l", DEFAULTS["finger_l"]))
    return "rect", fw, fl


def is_finger(sh, route, max_area=None) -> bool:
    """A bond finger / jumper land: unpinned copper on a routing layer, a
    rectangle or a round land (a polygon), no bigger than ``max_area``."""
    if not isinstance(sh, (Rectangle, Polygon)) or sh.layer not in route \
            or getattr(sh, "pin", ""):
        return False
    if max_area is None:
        max_area = FINGER_MAX_AREA
    x0, y0, x1, y1 = sh.bbox()
    return isinstance(sh, Rectangle) or (x1 - x0) * (y1 - y0) <= max_area


def fan_params(session, finger_w=None, finger_l=None, spacing=None, gap=None):
    """(fw, fl, sp, gp, lo, hi, tan_a) as fan_out() uses them."""
    from ..io.techfile import load_bond_rules
    br = load_bond_rules(session.library)
    _shape, fw, fl = finger_size(br, finger_w=finger_w, finger_l=finger_l)
    sp = float(DEFAULTS["spacing"] if spacing is None else spacing)
    if gap is None:
        try:
            R = session._rules_with_drc(session.freerouting_rules())
            gp = finger_gap(R, _channel(session))
        except Exception:
            gp = DEFAULTS["gap"]
    else:
        gp = float(gap)
    try:
        ang = float(session._hybrid_bond_rules().get("angle", 45.0))
    except Exception:
        ang = 45.0
    tan_a = math.tan(math.radians(max(5.0, min(85.0, ang))))
    return fw, fl, sp, gp, float(br["min_length"]), float(br["max_length"]), tan_a


def fan_out(session, cell_name: Optional[str] = None, refs=None, all_pads: bool = False,
            finger_w: Optional[float] = None, finger_l: Optional[float] = None,
            spacing: Optional[float] = None, gap: Optional[float] = None,
            layer=None, finger_shape: Optional[str] = None,
            finger_d: Optional[float] = None) -> dict:
    from ..io.techfile import load_bond_rules, load_net_names
    lib = session.library
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    cell = lib.get_cell(name)
    br = load_bond_rules(lib)
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    if not pad_layers:
        raise LayoutError("no die pad layers -- set them in Setup > Technology Properties, "
                          "Wire Bonds tab (the layer the bare dies' bond pads are on, e.g. 58)")
    blay = int(br["layer"])
    if blay < 0:
        raise LayoutError("no wire-bond layer -- set it in Setup > Technology Properties, "
                          "Wire Bonds tab")
    fshape, fw, fl = finger_size(br, finger_shape, finger_w, finger_l, finger_d)
    # an old fan-out's fingers may be bigger than the new ones (round
    # 150 replacing rectangles): take them off as well
    old_area = 4 * max(fw * fl, DEFAULTS["finger_w"] * DEFAULTS["finger_l"],
                       float(br.get("finger_w", 0)) * float(br.get("finger_l", 0)))
    sp = float(DEFAULTS["spacing"] if spacing is None else spacing)
    if gap is None:
        # the router keeps every track clear of a die by die_keepout; a
        # finger inside that ring (plus the clearance) can't be reached
        try:
            R = session._rules_with_drc(session.freerouting_rules())
            gp = finger_gap(R, _channel(session))
        except Exception:
            gp = DEFAULTS["gap"]
    else:
        gp = float(gap)
    if fw <= 0 or fl <= 0 or sp < 0 or gp < 0:
        raise LayoutError("finger width and length must be positive, spacing and gap 0 or more")
    flay = (lib.layers.resolve(layer) if layer is not None
            else session._finger_layer(session.freerouting_rules()))
    hb = session._hybrid_bond_rules()
    tan_a = math.tan(math.radians(max(5.0, min(85.0, float(hb.get("angle", 45.0))))))
    lo, hi = float(br["min_length"]), float(br["max_length"])
    ball = float(br["pad"]) / 2.0
    names = load_net_names(lib)
    want = {str(r).strip() for r in refs} if refs else None

    dies = []
    for r in cell.srefs:
        if not r.label or (want is not None and r.label not in want):
            continue
        pads = die_pads(lib, r.cell_name, pad_layers)
        if pads:
            dies.append((r, pads))
    if want is not None:
        missing = want - {r.label for r, _p in dies}
        if missing:
            raise LayoutError(f"not a placed bare die: {', '.join(sorted(missing))}")
    if not dies:
        raise LayoutError(f"no bare dies placed in {name} (an instance with a ref-des whose "
                          f"cell has pads on the die pad layers {pad_layers})")

    report = {"dies": {}, "fingers": 0, "skipped": {}, "overlaps": [], "layer": flay,
              "cell": name, "shape": fshape}
    # other parts' footprints and copper the new fingers should keep clear of
    others = []
    try:
        from ..io.techfile import load_resistor_geometry_rules
        ko = load_resistor_geometry_rules(lib).get("keepout_layer")
        skip = {blay} | ({int(ko)} if isinstance(ko, int) and ko >= 0 else set())
    except Exception:
        skip = {blay}
    for r in cell.srefs:
        if not r.label:                 # the header / substrate round everything
            continue
        # a printed resistor's dielectric keep-out is no clash for a finger
        # (copper): only its terminations, ink and glaze are
        b = _body_bbox(lib, r.cell_name, skip_layers=skip) or lib.cell_bbox(r.cell_name)
        if b:
            f = _xf(r)
            pts = [f((b[0], b[1])), f((b[2], b[3])), f((b[0], b[3])), f((b[2], b[1]))]
            others.append((r, (min(p[0] for p in pts), min(p[1] for p in pts),
                               max(p[0] for p in pts), max(p[1] for p in pts))))

    with session._batch():
        # bond fingers whose bond is gone (it was moved off, re-landed or
        # deleted) and that nothing else touches: taken off, so a re-fan
        # leaves no orphans round these dies
        near = [r for r, _p in dies]
        report["orphans_removed"] = remove_orphan_fingers(
            session, name, near_refs=near, reach=hi + max(fl, DEFAULTS["finger_l"]),
            max_area=old_area)
        for r, pads in dies:
            f = _xf(r)
            body = _body_bbox(lib, r.cell_name, skip_layers={blay}) or (-500, -500, 500, 500)
            use = [p for p in pads
                   if all_pads or not _unconnected(names.get(f"{r.label}.{p}"))]
            # -- take this die's old fan-out off (its bonds and their fingers)
            for p in pads:
                wx, wy = f(pads[p])
                for _ in range(4):
                    found = session.find_wire_bond((wx, wy), layer=blay, cell_name=name,
                                                   tol=ball + 20)
                    if found is None:
                        break
                    path, _balls = found
                    a, b = tuple(path.points[0]), tuple(path.points[-1])
                    far = b if math.hypot(a[0] - wx, a[1] - wy) <= math.hypot(b[0] - wx, b[1] - wy) \
                        else a
                    try:
                        session.delete_wire_bond((wx, wy), layer=blay, cell_name=name,
                                                 tol=ball + 20)
                    except LayoutError:
                        break
                    cell.shapes[:] = [
                        sh for sh in cell.shapes
                        if not (isinstance(sh, (Rectangle, Polygon)) and sh.layer == flay
                                and not getattr(sh, "pin", "")
                                and sh.bbox()[0] <= far[0] <= sh.bbox()[2]
                                and sh.bbox()[1] <= far[1] <= sh.bbox()[3]
                                and (sh.bbox()[2] - sh.bbox()[0]) * (sh.bbox()[3] - sh.bbox()[1])
                                <= old_area)]
            made = []
            for p, (fc, rect) in sorted(predict_fingers(body, pads, use, fw, fl, sp, gp, lo,
                                                        tan_a).items()):
                wpad, wland = f(pads[p]), f(fc)
                span = math.hypot(wland[0] - wpad[0], wland[1] - wpad[1])
                if span > hi:
                    report["skipped"][f"{r.label}.{p}"] = (
                        f"bond {span / 1000:.2f} mm longer than the maximum {hi / 1000:.2f} mm")
                    continue
                c = [f((rect[0], rect[1])), f((rect[2], rect[3]))]
                wr = (round(min(c[0][0], c[1][0])), round(min(c[0][1], c[1][1])),
                      round(max(c[0][0], c[1][0])), round(max(c[0][1], c[1][1])))
                try:
                    session.wire_bond([wpad, wland], layer=blay, cell_name=name)
                except LayoutError as e:
                    report["skipped"][f"{r.label}.{p}"] = str(e)
                    continue
                if fshape == "round":
                    cell.add_circle(flay, ((wr[0] + wr[2]) / 2.0, (wr[1] + wr[3]) / 2.0),
                                    fw / 2.0, segments=32)
                else:
                    cell.add_rectangle(flay, *wr)
                made.append(p)
                for o, ob in others:
                    if o is r:
                        continue
                    if ob[0] <= r.origin[0] <= ob[2] and ob[1] <= r.origin[1] <= ob[3]:
                        continue      # the package round the substrate: not a clash
                    if wr[0] < ob[2] and wr[2] > ob[0] and wr[1] < ob[3] and wr[3] > ob[1]:
                        report["overlaps"].append(f"{r.label}.{p} on {o.label or o.cell_name}")
                        break
            report["dies"][r.label] = sorted(made, key=lambda t: (len(t), t))
            report["fingers"] += len(made)
    session._notify()
    return report


def orphan_fingers(session, cell_name: str, near_refs=None, reach: Optional[float] = None,
                   max_area: Optional[float] = None) -> list:
    """Bond fingers with no wire bond: unpinned rectangles on a routing
    conductor, finger-sized (at most ``max_area``, default four default
    fingers), with no bond end on them and no other copper touching them
    -- what is left when a finger's bond has been moved off, re-landed or
    deleted. With ``near_refs`` (instances) only those within ``reach``
    um of one of them (default the bond rules' max length plus a finger
    length). Returns the shapes."""
    from shapely.geometry import LineString, box
    from ..io.techfile import load_bond_rules
    lib = session.library
    cell = lib.cells.get(cell_name)
    if cell is None:
        return []
    br = load_bond_rules(lib)
    blay = int(br.get("layer", -1))
    try:
        route = set(session._route_layers())
    except LayoutError:
        return []
    if max_area is None:
        max_area = 4 * DEFAULTS["finger_w"] * DEFAULTS["finger_l"]
    if reach is None:
        reach = float(br.get("max_length", 2500)) + DEFAULTS["finger_l"]
    ends = [p for sh in cell.shapes if isinstance(sh, Path) and sh.layer == blay
            and len(sh.points) == 2 for p in sh.points]
    zones = None
    if near_refs is not None:
        zones = []
        for r in near_refs:
            b = lib.cell_bbox(r.cell_name)
            if b:
                f = _xf(r)
                pts = [f((b[0], b[1])), f((b[2], b[3])), f((b[0], b[3])), f((b[2], b[1]))]
                zones.append((min(p[0] for p in pts) - reach, min(p[1] for p in pts) - reach,
                              max(p[0] for p in pts) + reach, max(p[1] for p in pts) + reach))
    copper = [sh for sh in cell.shapes if sh.layer in route]
    out = []
    for sh in copper:
        if not isinstance(sh, (Rectangle, Polygon)) or getattr(sh, "pin", ""):
            continue
        x0, y0, x1, y1 = sh.bbox()
        if (x1 - x0) * (y1 - y0) > max_area:
            continue
        if zones is not None and not any(z[0] <= x0 and x1 <= z[2] and z[1] <= y0 and y1 <= z[3]
                                         for z in zones):
            continue
        if any(x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1 for p in ends):
            continue
        g = box(x0, y0, x1, y1)
        touched = False
        for o in copper:
            if o is sh:
                continue
            ob = o.bbox()
            if ob[0] > x1 + 1 or ob[2] < x0 - 1 or ob[1] > y1 + 1 or ob[3] < y0 - 1:
                continue
            og = (LineString(o.points).buffer(o.width / 2.0) if isinstance(o, Path)
                  and len(o.points) >= 2 else box(*ob))
            if og.distance(g) <= 1:
                touched = True
                break
        if not touched:
            out.append(sh)
    return out


def remove_orphan_fingers(session, cell_name: str, near_refs=None, reach=None,
                          max_area=None) -> int:
    """Delete orphan_fingers() (call inside the caller's undo step); how many."""
    doomed = {id(s) for s in orphan_fingers(session, cell_name, near_refs, reach, max_area)}
    if doomed:
        cell = session.library.get_cell(cell_name)
        cell.shapes[:] = [s for s in cell.shapes if id(s) not in doomed]
    return len(doomed)


# --- keeping a die's bonds with it when it moves -------------------------------------

def _inverse(f):
    """The inverse of an instance transform f (an affine map: rotation,
    mirror, magnification, offset)."""
    t = f((0.0, 0.0))
    a = f((1.0, 0.0))
    b = f((0.0, 1.0))
    ax, ay = a[0] - t[0], a[1] - t[1]
    bx, by = b[0] - t[0], b[1] - t[1]
    det = ax * by - bx * ay

    def g(p):
        x, y = p[0] - t[0], p[1] - t[1]
        return ((x * by - y * bx) / det, (ax * y - ay * x) / det)
    return g


def carry_bonds(session, cell_name: str, moved: dict, tol: float = 2.0) -> dict:
    """A die has moved: bring its fan-out with it. ``moved`` = {ref: (f_old,
    f_new, part_cell)} -- the instance transforms before and after. Every
    wire bond (bond-layer path, with its end balls) that has an end on one of
    the die's pads, and the bond finger (an unpinned rectangle on a routing
    conductor) under its other end, are moved by the same change of place
    and turn, so they stay where they were relative to the die. A bond whose
    other end is on another die is left alone. Call inside the caller's
    undo step. Returns {"bonds", "fingers"} moved."""
    from ..io.techfile import load_bond_rules
    from ..core.shapes import Polygon
    lib = session.library
    cell = lib.cells[cell_name]
    br = load_bond_rules(lib)
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    blay = int(br.get("layer", -1))
    out = {"bonds": 0, "fingers": 0}
    if not pad_layers or blay < 0 or not moved:
        return out
    try:
        route = set(session._route_layers())
    except LayoutError:
        route = set()
    bonds = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer == blay
             and len(sh.points) == 2]
    balls = [sh for sh in cell.shapes if isinstance(sh, Polygon) and sh.layer == blay]
    fingers = [sh for sh in cell.shapes if is_finger(sh, route)]
    # every die pad in the cell, where it was before anything moved
    old_pads = []
    for r in cell.srefs:
        if not r.label:
            continue
        f_old = moved[r.label][0] if r.label in moved else _xf(r)
        cname = moved[r.label][2] if r.label in moved else r.cell_name
        for v in die_pads(lib, cname, pad_layers).values():
            old_pads.append((r.label, f_old(v)))

    def near(p, q):
        return abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol

    def owner(p):
        for ref, w in old_pads:
            if near(p, w):
                return ref
        return None
    done = set()
    for ref, (f_old, f_new, _cname) in moved.items():
        inv = _inverse(f_old)

        def mv(p, inv=inv, f_new=f_new):
            x, y = f_new(inv(p))
            return (int(round(x)), int(round(y)))
        if all(near(f_old(q), f_new(q)) for q in ((0.0, 0.0), (1000.0, 0.0), (0.0, 1000.0))):
            continue                                  # didn't move
        for sh in bonds:
            if id(sh) in done:
                continue
            a, b = sh.points[0], sh.points[1]
            oa, ob = owner(a), owner(b)
            if ref not in (oa, ob):
                continue
            other = ob if oa == ref else oa
            if other is not None and other != ref:
                continue                              # die to die: not this one's alone
            land = b if oa == ref else a
            for ball in balls:
                if id(ball) in done:
                    continue
                x0, y0, x1, y1 = ball.bbox()
                c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
                if near(c, a) or near(c, b):
                    ball.points = [mv(p) for p in ball.points]
                    done.add(id(ball))
            for fg in fingers:
                if id(fg) in done:
                    continue
                x0, y0, x1, y1 = fg.bbox()
                if x0 - tol <= land[0] <= x1 + tol and y0 - tol <= land[1] <= y1 + tol:
                    fg.points = [mv(p) for p in fg.points]
                    done.add(id(fg))
                    out["fingers"] += 1
            sh.points = [mv(a), mv(b)]
            done.add(id(sh))
            out["bonds"] += 1
    return out


#: a bond end this near (um) a die pad but not on it is a die bond knocked off
#: its pad, not a jumper
OFF_PAD_REACH = 600.0


def bond_faults(session, cell_name: str, tol: float = 2.0) -> list:
    """Every die-pad-to-substrate wire bond that is broken: its substrate
    end lands on nothing (no finger, land or pad under it), or it is longer
    or shorter than the Wire Bonds tab allows. Die-to-die bonds and bonds
    with no die end (header bonds) are not checked. Returns [{"die",
    "pin", "end" (the substrate end), "length", "why"}]; [] when the bond
    rules name no bond layer or die pad layers. A bond with no end on a
    die pad but one end within OFF_PAD_REACH of a pad, on no copper, is a
    die bond knocked off its pad: reported against that pad."""
    from ..io.techfile import load_bond_rules
    lib = session.library
    cell = lib.cells.get(cell_name)
    br = load_bond_rules(lib)
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    blay = int(br.get("layer", -1))
    if cell is None or not pad_layers or blay < 0:
        return []
    lo = float(br.get("min_length") or 0.0)
    hi = float(br.get("max_length") or 0.0)
    pads = []
    for r in cell.srefs:
        if r.label:
            f = _xf(r)
            for pin, v in die_pads(lib, r.cell_name, pad_layers).items():
                pads.append((r.label, str(pin), f(v)))

    def owner(p):
        for ref, pin, w in pads:
            if abs(p[0] - w[0]) <= tol and abs(p[1] - w[1]) <= tol:
                return ref, pin
        return None
    # what a bond can land on: copper on the routing conductors (not the
    # substrate outline, a keep-out or a dielectric, whose boxes cover the
    # whole board)
    try:
        cu = {l for l in session._route_layers() if l is not None and l >= 0}
    except Exception:
        cu = set()
    lands = [sh.bbox() for sh in cell.shapes
             if sh.layer != blay and (not cu or sh.layer in cu) and hasattr(sh, "bbox")
             and not isinstance(sh, Path)]
    # a track counts where its copper is, not its whole bounding box (an
    # L-shaped track's box covers empty board a lost finger left behind)
    tracks = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer != blay
              and (not cu or sh.layer in cu)]

    def on_track(p):
        for t in tracks:
            pts = [tuple(q) for q in t.points]
            hw = t.width / 2.0 + tol
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                dx, dy = bx - ax, by - ay
                L2 = dx * dx + dy * dy
                u = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L2))
                if math.hypot(p[0] - ax - u * dx, p[1] - ay - u * dy) <= hw:
                    return True
        return False
    out = []
    # two bonds landing on top of each other (substrate ends closer than the
    # ball): each needs its own place on the copper
    ball = float(br.get("pad") or 0.0)
    subs = []                                     # (end, die, pin) of every substrate end
    for sh in cell.shapes:
        if isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2:
            a, b = tuple(sh.points[0]), tuple(sh.points[1])
            oa, ob = owner(a), owner(b)
            if oa and not ob:
                subs.append((b, oa, a))
            elif ob and not oa:
                subs.append((a, ob, b))
            elif not oa and not ob:
                subs += [(a, None, None), (b, None, None)]
    stacked = set()
    for i in range(len(subs)):
        for j in range(i + 1, len(subs)):
            (p, oi, di), (q, oj, dj) = subs[i], subs[j]
            if ball > 0 and math.hypot(p[0] - q[0], p[1] - q[1]) < ball:
                for (e, o, d), other in (((p, oi, di), oj), ((q, oj, dj), oi)):
                    if o and o not in stacked:
                        stacked.add(o)
                        who = f"{other[0]}.{other[1]}" if other else "a jumper"
                        out.append({"die": o[0], "pin": o[1], "end": e,
                                    "length": round(math.hypot(e[0] - d[0], e[1] - d[1])),
                                    "why": f"lands on top of {who}'s bond "
                                           f"({math.hypot(p[0] - q[0], p[1] - q[1]) / 1000:.3f} mm "
                                           "apart) -- each bond needs its own place on the copper"})
    for sh in cell.shapes:
        if not (isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2):
            continue
        a, b = tuple(sh.points[0]), tuple(sh.points[1])
        oa, ob = owner(a), owner(b)
        if oa is None and ob is None:
            # no end on a die pad: a jumper -- or a die bond knocked off
            # its pad (moved as a whole), which connects nothing at all
            near = min(((math.hypot(e[0] - w[0], e[1] - w[1]), ref, pin, e)
                        for ref, pin, w in pads for e in (a, b)), default=None)
            if near is not None and near[0] <= OFF_PAD_REACH and not on_track(near[3]) \
                    and not any(x0 - tol <= near[3][0] <= x1 + tol and y0 - tol <= near[3][1] <= y1 + tol
                                for x0, y0, x1, y1 in lands):
                # (a jumper's end sits on its land; a knocked-off die end on no copper)
                d, ref, pin, e = near
                out.append({"die": ref, "pin": pin, "end": e,
                            "length": round(math.hypot(b[0] - a[0], b[1] - a[1])),
                            "why": f"its die end is {d / 1000:.2f} mm off the {ref}.{pin} pad "
                                   "(the bond connects nothing)"})
            continue
        if oa is not None and ob is not None:
            continue                              # die to die
        (ref, pin), land = (oa, b) if oa else (ob, a)
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        why = []
        if not any(x0 - tol <= land[0] <= x1 + tol and y0 - tol <= land[1] <= y1 + tol
                   for x0, y0, x1, y1 in lands) and not on_track(land):
            why.append("lands on nothing (no bond finger)")
        if hi > 0 and length > hi + tol:
            why.append(f"{length / 1000:.2f} mm, over the {hi / 1000:.2f} mm maximum")
        elif lo > 0 and length < lo - tol:
            why.append(f"{length / 1000:.2f} mm, under the {lo / 1000:.2f} mm minimum")
        if why:
            out.append({"die": ref, "pin": pin, "end": land, "length": round(length),
                        "why": "; ".join(why)})
    return out


def die_fanout(session, cell_name: str, refs, tol: float = 2.0) -> list:
    """The shapes that belong to the dies ``refs`` (labels) as they sit
    now: every wire bond (bond-layer path) with an end on one of their die
    pads and its other end not on another die's pad, the bond's end balls,
    and the bond finger (an unpinned rectangle on a routing conductor)
    under its far end -- what carry_bonds() moves after the fact, found
    before a drag so the canvas can move them live with the die. A bond
    between two of the dies in ``refs`` is included once. [] when the bond
    rules name no die pad layers or bond layer."""
    from ..io.techfile import load_bond_rules
    from ..core.shapes import Polygon
    refs = set(refs or ())
    lib = session.library
    cell = lib.cells.get(cell_name)
    br = load_bond_rules(lib)
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    blay = int(br.get("layer", -1))
    if cell is None or not refs or not pad_layers or blay < 0:
        return []
    try:
        route = set(session._route_layers())
    except LayoutError:
        route = set()
    pads = []                                     # (ref, point) for every die pad
    for r in cell.srefs:
        if r.label:
            f = _xf(r)
            for v in die_pads(lib, r.cell_name, pad_layers).values():
                pads.append((r.label, f(v)))

    def near(p, q):
        return abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol

    def owner(p):
        for ref, w in pads:
            if near(p, w):
                return ref
        return None
    balls = [sh for sh in cell.shapes if isinstance(sh, Polygon) and sh.layer == blay]
    fingers = [sh for sh in cell.shapes if is_finger(sh, route)]
    out, seen = [], set()

    def take(sh):
        if id(sh) not in seen:
            seen.add(id(sh))
            out.append(sh)
    for sh in cell.shapes:
        if not (isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2):
            continue
        a, b = sh.points
        oa, ob = owner(a), owner(b)
        if oa in refs and (ob is None or ob in refs):
            land = b
        elif ob in refs and oa is None:
            land = a
        else:
            continue                              # not one of these dies' own bonds
        take(sh)
        for ball in balls:
            x0, y0, x1, y1 = ball.bbox()
            c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            if near(c, a) or near(c, b):
                take(ball)
        if ob is None or oa is None:              # a finger only at a free end
            for fg in fingers:
                x0, y0, x1, y1 = fg.bbox()
                if x0 - tol <= land[0] <= x1 + tol and y0 - tol <= land[1] <= y1 + tol:
                    take(fg)
    return out

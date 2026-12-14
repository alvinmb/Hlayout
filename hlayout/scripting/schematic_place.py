# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Schematic interactive placement -- the parts of the schematic's netlist,
what each one places as, its state in the layout, and placing one near the
parts it connects to. No Tk here (gui/schematic_window.py is the window).

  parts(session)            {ref: Part} -- kind cell / resistor / header /
                            none, the cell (or why it can't be placed)
  states(session, parts)    {ref: state} -- unplaced, placed, wrong (placed
                            with another cell than the map gives), cant,
                            header (the package -- excluded)
  next_unplaced(...)        the unplaced part with most connections to parts
                            already placed (ties: reference order)
  place_near(session, ref)  place it as one undo step, its body centred on
                            the nearest free spot to the centroid of the pins
                            it connects to (placed parts' pins and the I/O
                            pads of header pins); None with no such pins
                            unless ``at`` is given

The layout is the truth for what is placed: an instance whose label is the
reference designator. The schematic is never written.
"""

import math
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..core.errors import LayoutError

UNPLACED, PLACED, WRONG, CANT, HEADER = "unplaced", "placed", "wrong", "cant", "header"
STATES = (UNPLACED, PLACED, WRONG, CANT, HEADER)


class NoSpotError(LayoutError):
    """No short-free spot near the part's connections (place_near)."""


@dataclass
class Part:
    ref: str
    kind: str               # cell | resistor | header | none
    cell: Optional[str]     # the cell it places as (cell kind)
    reason: str = ""        # why it can't be placed (kind none)
    value: str = ""
    footprint: str = ""


def _ref_key(ref: str):
    m = re.match(r"([A-Za-z#]*)(\d*)", ref)
    return (m.group(1), int(m.group(2)) if m and m.group(2) else 0, ref)


def load_netlist(session, path: Optional[str] = None):
    """(Netlist, path) of the schematic: ``path`` or the last-read one."""
    from ..io.kicad_netlist import read_netlist
    from .schematic_check import netlist_path
    p = netlist_path(session.library, path)
    return read_netlist(p), p


def header_ref(netlist) -> Optional[str]:
    from .schematic_check import _header_ref
    return _header_ref(netlist)


def parts(session, netlist=None, path: Optional[str] = None) -> Dict[str, Part]:
    """{ref: Part} for every component of the netlist."""
    from . import autoplace_session as ap
    from .netlist_flow import _is_resistor
    if netlist is None:
        netlist, path = load_netlist(session, path)
    S = ap.load_settings(session.library)
    try:
        fmap = ap.merged_footprint_map(session, path) if path else dict(S["footprint_map"])
    except Exception:
        fmap = dict(S.get("footprint_map") or {})
    avail = ap._Cells(session)
    hdr = header_ref(netlist)
    out = {}
    for ref, comp in netlist.components.items():
        forced = comp.fields.get("HL_Cell")
        if forced and forced in avail.cells:
            cell = forced
        else:
            cell = ap.match_footprint(avail, comp.footprint, fmap, ref=ref)
        common = dict(value=comp.value or "", footprint=comp.footprint or "")
        if ref == hdr or ap._is_header(ref, comp, cell or ""):
            out[ref] = Part(ref, "header", cell, "the module's header / package", **common)
        elif cell is not None:
            out[ref] = Part(ref, "cell", cell, **common)
        elif _is_resistor(comp):
            out[ref] = Part(ref, "resistor", None, **common)
        elif comp.footprint:
            out[ref] = Part(ref, "none", None,
                            f"no cell for footprint {comp.footprint} -- map it in Auto Place "
                            "(Map footprint) or the cell map", **common)
        else:
            out[ref] = Part(ref, "none", None, "no footprint and not a printed resistor", **common)
    return out


def placed_instances(session, cell_name: Optional[str] = None) -> Dict[str, object]:
    """{label: sref} in the cell."""
    name = cell_name or session.current_cell_name
    cell = session.library.cells.get(name)
    return {r.label: r for r in cell.srefs if r.label} if cell is not None else {}


def states(session, prts: Dict[str, Part], cell_name: Optional[str] = None) -> Dict[str, str]:
    placed = placed_instances(session, cell_name)
    out = {}
    for ref, p in prts.items():
        r = placed.get(ref)
        if p.kind == "header":
            out[ref] = HEADER
        elif r is not None:
            if p.kind == "cell" and p.cell and r.cell_name != p.cell \
                    and not r.cell_name.startswith(p.cell + "_"):
                out[ref] = WRONG
            else:
                out[ref] = PLACED
        elif p.kind == "none":
            out[ref] = CANT
        else:
            out[ref] = UNPLACED
    return out


def _connections(netlist, ref: str) -> List[Tuple[str, str]]:
    """[(other ref, other pin)] sharing a net with any pin of ``ref``
    (unconnected / no-name nets skipped)."""
    from .schematic_check import _skip_net
    out = []
    for net in netlist.nets:
        if _skip_net(net.name):
            continue
        if not any(n.ref == ref for n in net.nodes):
            continue
        out.extend((n.ref, n.pin) for n in net.nodes if n.ref != ref)
    return out


def next_unplaced(session, netlist, prts, sts) -> Optional[str]:
    placed = {r for r, s in sts.items() if s in (PLACED, WRONG)}
    hdr = header_ref(netlist)
    best, score = None, None
    for ref in sorted(prts, key=_ref_key):
        if sts.get(ref) != UNPLACED:
            continue
        n = sum(1 for o, _ in _connections(netlist, ref) if o in placed or o == hdr)
        if score is None or n > score:
            best, score = ref, n
    return best


def _world_pins(session, cell, sref) -> Dict[str, Tuple[float, float]]:
    from .autoplace_session import _xf, cell_pins
    f = _xf(sref)
    return {k: f(v) for k, v in cell_pins(session.library, sref.cell_name).items()}


def target_point(session, netlist, ref: str, cell_name: Optional[str] = None):
    """Centroid of the pins ``ref`` connects to that are already in the
    layout, or None."""
    from .autoplace_session import io_pads
    name = cell_name or session.current_cell_name
    cell = session.library.cells[name]
    placed = placed_instances(session, name)
    hdr = header_ref(netlist)
    io = {}
    if hdr:
        try:
            io = {pin: ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
                  for pin, b in io_pads(session.library, cell, session._boundary_layer())}
        except Exception:
            io = {}
    pins_of = {}
    pts = []
    for other, pin in _connections(netlist, ref):
        if other == hdr:
            if pin in io:
                pts.append(io[pin])
            continue
        r = placed.get(other)
        if r is None:
            continue
        if other not in pins_of:
            pins_of[other] = _world_pins(session, cell, r)
        p = pins_of[other].get(str(pin))
        if p is not None:
            pts.append(p)
    if not pts:
        return None
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def _sref_box(session, r, skip_layers=()):
    from .autoplace_session import _body_bbox, _xf
    b = _body_bbox(session.library, r.cell_name, skip_layers=skip_layers)
    if not b:
        return None
    f = _xf(r)
    pts = [f((b[0], b[1])), f((b[2], b[3])), f((b[0], b[3])), f((b[2], b[1]))]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _bond_layers(lib):
    """Layers that are no part of a part's body: its wire bonds, and a
    printed resistor's dielectric keep-out (it only keeps crossovers off
    the ink; another part may sit in it -- as Auto Place counts it)."""
    from ..io.techfile import load_bond_rules
    out = set()
    try:
        out.add(int(load_bond_rules(lib)["layer"]))
    except Exception:
        pass
    try:
        from ..io.techfile import load_resistor_geometry_rules
        ko = load_resistor_geometry_rules(lib).get("keepout_layer")
        if isinstance(ko, int) and not isinstance(ko, bool) and ko >= 0:
            out.add(int(ko))
    except Exception:
        pass
    return out


def _copper_layers(lib) -> set:
    """Conductor layers and printed-resistor ink: what a part's copper must
    keep its spacing from (a part on another part's copper is a short)."""
    from .autoplace_session import conductor_layers
    out = set(int(x) for x in conductor_layers(lib))
    try:
        from ..io.techfile import load_resistor_geometry_rules
        out |= {int(v) for v in (load_resistor_geometry_rules(lib).get("ink_layers") or {}).values()}
    except Exception:
        pass
    return out


def _matrix(r):
    th = math.radians(float(r.rotation))
    c, s = math.cos(th), math.sin(th)
    m = r.magnification or 1.0
    f = -1.0 if r.x_reflection else 1.0
    return [m * c, -m * s * f, m * s, m * c * f, float(r.origin[0]), float(r.origin[1])]


def _cell_copper(lib, cell_name, layers, cache, depth=0):
    """Union of a cell's shapes on ``layers`` (its instances' too), in its
    own coordinates; cached per cell."""
    from shapely.affinity import affine_transform
    from shapely.ops import unary_union
    if cell_name in cache:
        return cache[cell_name]
    cell = lib.cells.get(cell_name)
    geoms = []
    if cell is not None and depth < 16:
        from .orphans import _geom
        for sh in cell.shapes:
            if sh.layer in layers:
                g = _geom(sh)
                if g is not None:
                    geoms.append(g)
        for r in cell.srefs:
            g = _cell_copper(lib, r.cell_name, layers, cache, depth + 1)
            if g is not None and not g.is_empty:
                geoms.append(affine_transform(g, _matrix(r)))
    g = unary_union(geoms) if geoms else None
    cache[cell_name] = g
    return g


class _CopperCheck:
    """Does the part, moved by (dx, dy), short anything? Built once per
    placement from the layout as it is without the part:

    * route-layer copper is traced into connected pieces (NetTracer), each
      with the nets of the pads on it; a pad of the part may touch a piece
      that carries its own net and nothing else (the track that already
      ends on it), every other piece must stay ``clearance`` away;
    * the part's other copper (resistor ink, copper that is no pin) must
      stay ``clearance`` from all copper."""

    def __init__(self, session, cell_name, sref, clearance, pin_nets, tracer=None):
        from shapely.affinity import affine_transform
        from shapely.strtree import STRtree
        from .orphans import _geom
        from ..io.techfile import load_net_names
        lib = session.library
        cell = lib.cells[cell_name]
        self.ok_all = True
        layers = _copper_layers(lib)
        tr = tracer
        if tr is None:
            try:
                tr = session.net_tracer(cell_name=cell_name)
            except Exception:
                tr = None
        route = set(tr.layers) if tr is not None else set()
        # traced pieces and their nets
        self.nodes = []
        if tr is not None:
            names = load_net_names(lib)
            by_root = {}
            for pin, j in tr.pin_node.items():
                n = names.get(pin)
                if n:
                    by_root.setdefault(tr.dsu.find(j), set()).add(n)
            for j, (lay, g) in enumerate(tr.nodes):
                self.nodes.append((g, frozenset(by_root.get(tr.dsu.find(j), ()))))
        self.tree = STRtree([g for g, _ in self.nodes]) if self.nodes else None
        # the rest of the copper (ink, other conductors): no nets
        rest = []
        for sh in cell.shapes:
            if sh.layer in layers and sh.layer not in route:
                g = _geom(sh)
                if g is not None:
                    rest.append(g)
        cache = {}
        other = layers - route
        for r in cell.srefs:
            if r is sref:
                continue
            g = _cell_copper(lib, r.cell_name, other, cache)
            if g is not None and not g.is_empty:
                rest.append(affine_transform(g, _matrix(r)))
        self.rest = STRtree(rest) if rest else None
        # the part at origin (0, 0): its pads (with nets) and other copper
        r0 = type("R", (), {})()
        r0.rotation, r0.magnification, r0.x_reflection = sref.rotation, sref.magnification, \
            sref.x_reflection
        r0.origin = (0, 0)
        M = _matrix(r0)
        self.pads, self.loose = [], []
        self.part_nets = frozenset(n for n in pin_nets.values() if n)
        part = lib.cells.get(sref.cell_name)

        def walk(c, mat, depth):
            if c is None or depth > 16:
                return
            for sh in c.shapes:
                if sh.layer not in layers:
                    continue
                g = _geom(sh)
                if g is None:
                    continue
                g = affine_transform(g, mat).buffer(clearance, join_style=2)
                pin = str(getattr(sh, "pin", "") or "")
                if pin and sh.layer in route:
                    self.pads.append((g, pin_nets.get(pin)))
                else:
                    self.loose.append(g)
            for ch in c.srefs:
                cm = _matrix(ch)
                # compose: mat o cm
                a, b, d, e, xo, yo = mat
                a2, b2, d2, e2, xo2, yo2 = cm
                walk(lib.cells.get(ch.cell_name),
                     [a * a2 + b * d2, a * b2 + b * e2, d * a2 + e * d2, d * b2 + e * e2,
                      a * xo2 + b * yo2 + xo, d * xo2 + e * yo2 + yo], depth + 1)
        walk(part, M, 0)

    def ok(self, dx, dy) -> bool:
        from shapely.affinity import translate
        for g, net in self.pads:
            gt = translate(g, dx, dy)
            if self.tree is not None:
                for j in self.tree.query(gt, predicate="intersects"):
                    nets = self.nodes[int(j)][1]
                    if not (net and nets and nets <= {net}):
                        return False
            if self.rest is not None and len(self.rest.query(gt, predicate="intersects")):
                return False
        mine = self.part_nets
        for g in self.loose:
            gt = translate(g, dx, dy)
            if self.tree is not None:
                for j in self.tree.query(gt, predicate="intersects"):
                    nets = self.nodes[int(j)][1]
                    # resistor ink overlaps its terminations, so the tracks
                    # ending on them come close: only the part's own nets
                    if not (nets and nets <= mine):
                        return False
            if self.rest is not None and len(self.rest.query(gt, predicate="intersects")):
                return False
        return True


def free_spot(session, cell_name, sref, near, step: Optional[float] = None,
              clearance: Optional[float] = None, region=None, max_rings: int = 80,
              grid: int = 1, pin_nets: Optional[dict] = None, tracer=None,
              rotations=(0.0, 90.0, 180.0, 270.0)):
    """An origin and rotation for ``sref`` (already in the cell) that put
    its body, plus ``clearance``, clear of every other part's body and its
    copper clear of every other net's copper (_CopperCheck: it shorts
    nothing), as close to ``near`` (its body centre) as the search finds,
    inside ``region`` (x0, y0, x1, y1) when given. Each of ``rotations``
    is tried; at the same distance the earlier one wins. The origin goes
    on ``grid``. Returns ((x, y), rotation), or None when no such spot is
    within reach."""
    from .autoplace_session import _copper_space
    lib = session.library
    cell = lib.cells[cell_name]
    skip = _bond_layers(lib)
    if clearance is None:
        clearance = max(_copper_space(session), 150.0)
    old = (sref.origin, sref.rotation)
    if tracer is None:
        try:
            tracer = session.net_tracer(cell_name=cell_name)
        except Exception:
            tracer = None
    # what each rotation needs: body half-sizes, body centre offset, copper check
    rots = []
    for rot in rotations:
        sref.origin, sref.rotation = (0, 0), float(rot)
        box0 = _sref_box(session, sref, skip) or (-500, -500, 500, 500)
        cx0, cy0 = (box0[0] + box0[2]) / 2.0, (box0[1] + box0[3]) / 2.0
        hw = (box0[2] - box0[0]) / 2.0 + clearance
        hh = (box0[3] - box0[1]) / 2.0 + clearance
        area = max(1.0, (box0[2] - box0[0]) * (box0[3] - box0[1]))
        cu = _CopperCheck(session, cell_name, sref, clearance, pin_nets or {}, tracer)
        rots.append((float(rot), cx0, cy0, hw, hh, area, cu))
    sref.origin, sref.rotation = old
    part_area = rots[0][5]
    obst = []
    for r in cell.srefs:
        if r is sref:
            continue
        b = _sref_box(session, r, skip)
        if b is None:
            continue
        # the package / substrate (J1 round the substrate, a substrate
        # cell) is the area to place in, not an obstacle: anything that
        # spans the placement region, or is far bigger than the part and
        # round the point aimed for
        if region is not None and b[0] <= region[0] and b[2] >= region[2] \
                and b[1] <= region[1] and b[3] >= region[3]:
            continue
        if (b[2] - b[0]) * (b[3] - b[1]) > 20.0 * part_area and \
                b[0] <= near[0] <= b[2] and b[1] <= near[1] <= b[3]:
            continue
        obst.append(b)
    if step is None:
        step = max(100.0, min(min(r[3], r[4]) for r in rots) / 2.0)
    g = max(1, int(grid or 1))
    step = max(g, round(step / g) * g)

    def ok(x, y, R):
        _rot, cx0, cy0, hw, hh, _a, cu = R
        if region is not None and (x - hw + clearance < region[0] or x + hw - clearance > region[2]
                                   or y - hh + clearance < region[1]
                                   or y + hh - clearance > region[3]):
            return False
        for b in obst:
            if x + hw > b[0] and x - hw < b[2] and y + hh > b[1] and y - hh < b[3]:
                return False
        return cu.ok(x - cx0, y - cy0)
    nx, ny = near
    best = None
    for ring in range(max_rings + 1):
        cands = []
        for i in range(-ring, ring + 1):
            for j in (-ring, ring):
                cands.append((i, j))
                if abs(i) != ring:
                    cands.append((j, i))
        for i, j in sorted(set(cands), key=lambda t: t[0] * t[0] + t[1] * t[1]):
            for k, R in enumerate(rots):
                cx0, cy0 = R[1], R[2]
                # the origin on the grid, and the check made where it really lands
                x = round((nx + i * step - cx0) / g) * g + cx0
                y = round((ny + j * step - cy0) / g) * g + cy0
                d = math.hypot(x - nx, y - ny)
                if best is not None and (d, k) >= best[0]:
                    continue
                if ok(x, y, R):
                    best = ((d, k), x, y, R)
        # anything found in this ring is closer than whatever the next
        # ring can give by more than one step
        if best is not None and best[0][0] <= (ring + 0.5) * step:
            break
    if best is None:
        return None
    _dk, x, y, R = best
    return (int(round(x - R[1])), int(round(y - R[2]))), R[0]


def _region(session, cell):
    try:
        sub = session._substrate_box(cell)
        return sub.bounds if sub is not None else None
    except Exception:
        return None


def place_near(session, ref: str, netlist=None, prts=None, cell_name: Optional[str] = None,
               at=None, path: Optional[str] = None, grid: int = 10):
    """Place schematic part ``ref`` (one undo step) near the parts it
    connects to -- or at ``at`` (body centre) when given or when it has
    no placed connections and ``at`` is given; the origin goes on ``grid``
    (DBU). Returns the sref, or None
    when there is nowhere to aim for (no placed connections, no ``at``).
    Raises LayoutError for a part that is placed already or can't be."""
    from . import autoplace_session as ap
    if netlist is None:
        netlist, path = load_netlist(session, path)
    if prts is None:
        prts = parts(session, netlist, path)
    p = prts.get(ref)
    if p is None:
        raise LayoutError(f"{ref} is not in the schematic's netlist")
    name = cell_name or session.current_cell_name
    if name not in session.library.cells:
        raise LayoutError("no current cell")
    if ref in placed_instances(session, name):
        raise LayoutError(f"{ref} is placed already")
    if p.kind == "header":
        raise LayoutError(f"{ref} is the module's header / package -- not placed from the schematic")
    if p.kind == "none":
        raise LayoutError(f"{ref}: {p.reason}")
    near = target_point(session, netlist, ref, name)
    if near is None:
        near = at
    if near is None:
        return None
    cell = session.library.cells[name]
    from .schematic_check import _skip_net
    pin_nets = {}
    for net in netlist.nets:
        if _skip_net(net.name):
            continue
        for n in net.nodes:
            if n.ref == ref:
                pin_nets[str(n.pin)] = net.name.lstrip("/")
    try:
        tracer = session.net_tracer(cell_name=name)      # the layout without the part
    except Exception:
        tracer = None
    try:
        with session._batch():
            if p.kind == "resistor" and ref in session.library.cells:
                # its printed resistor cell is still in the design (the part was
                # deleted from the layout, not the cell): place that again
                prev = session.current_cell_name
                session.current_cell_name = name
                try:
                    sref = session.place_cell(ref, (0, 0), label=ref)
                finally:
                    session.current_cell_name = prev
            elif p.kind == "resistor":
                comp = netlist.components[ref]
                S = ap.load_settings(session.library)
                info = {"generated": [], "skipped": []}
                prev = session.current_cell_name
                session.current_cell_name = name
                try:
                    cn = ap._make_resistor(session, comp, {}, S, info)
                finally:
                    session.current_cell_name = prev
                if cn is None:
                    raise LayoutError(f"{ref}: can't size a printed resistor for value "
                                      f"{comp.value!r} -- design it in the Resistor Designer")
                sref = next((r for r in cell.srefs if r.label == ref), None)
                if sref is None:
                    sref = next((r for r in reversed(cell.srefs) if r.cell_name == cn), None)
                    if sref is None:
                        raise LayoutError(f"{ref}: the resistor was made but not placed")
                    sref.label = ref
            else:
                cn = ap.use_cell(session, p.cell)
                prev = session.current_cell_name
                session.current_cell_name = name
                try:
                    sref = session.place_cell(cn, (0, 0), label=ref)
                finally:
                    session.current_cell_name = prev
            spot = free_spot(session, name, sref, near, region=_region(session, cell),
                             grid=grid, pin_nets=pin_nets, tracer=tracer)
            if spot is None:
                raise NoSpotError(f"{ref}: no free spot near its connections -- every place "
                                  "within reach would touch other copper; make room, or place "
                                  "it by hand")
            sref.origin, sref.rotation = spot
    except LayoutError:
        session.undo()                  # nothing placed, nothing made
        raise
    session._notify()
    return sref

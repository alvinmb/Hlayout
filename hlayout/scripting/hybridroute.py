# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hybrid Route: route the open design with the chip-and-wire hybrid router
(the Freerouting fork in router/, HybridRouterCli) -- on one conductor with
wire-bond jumpers as the only crossings, or on two with dielectric
crossovers -- and bring the result back into the same cell.

  export_design()  the cell as hybrid.json: the substrate (boundary layer),
                   every bare die with its pads and its fixed bonds and
                   fingers (Fan Out Die Bonds), each two-pin part as a fixed
                   component (printed resistors as obstacles), the I/O pads
                   and any other part's pads as external pads, and the rules;
  run_router()     HybridRouterCli in a separate process;
  apply_routed()   the routed tracks, crossover windows, the fingers and
                   jumper lands the router added and its new bonds and
                   jumpers, drawn into the cell -- the old tracks and the
                   last Hybrid Route's additions taken out first. One undo
                   step.

Tools > Hybrid Route..., HYBRID ROUTE, Session.hybrid_route().
"""
import json
import math
import os
import tempfile
from typing import Optional

from ..core.errors import LayoutError
from ..core.shapes import Path, Polygon, Rectangle
from .autoplace_session import _HEADER_REF, _is_header, _xf, io_pads

MAIN_CLASS = "app.freerouting.cli.hybrid.HybridRouterCli"
ADDED_KEY = "hybrid_route_added"         # tech_params: what the last run drew
SETTINGS_KEY = "hybrid_route_settings"   # tech_params: the window's choices

#: Hybrid Route's own settings (saved with the design). 90-degree routing,
#: the nets to leave unrouted, shorten tracks and remove jogs are the
#: Autoroute (Freerouting) rules', shared by both routers.
DEFAULTS = {"max_jumpers": 0, "jumper_cost": 50.0, "crossover_cost": 10.0, "grid": 100,
            "ripup_passes": 3, "engine": "auto",
            # printed crossover geometry (um): local dielectric past the bridge
            # each side; dielectric end -> COND1 contact gap; contact square
            # (0 = the track width)
            "xo_diel_side": 300.0, "xo_diel_gap": 300.0, "xo_contact": 0.0,
            # nudge: after a PathFinder route, move unlocked parts to let what
            # is left open through (passes; most any part moves in total, um)
            "nudge_passes": 3, "nudge_max": 500.0,
            # a 1st-conductor track may run under a chip part, between its
            # terminals (the spacing rules still apply to the terminals)
            "under_chips": False,
            # PathFinder, two conductors: the 2nd conductor a full routing
            # layer under a dielectric sheet, joined by vias (not local strips)
            "full_dielectric": False,
            # after a PathFinder route with local crossovers: re-route each
            # net that has one with crossovers priced out, and keep the
            # result if it routes on the 1st conductor alone for less
            # (xover_cleanup.remove_needless_crossovers)
            "drop_needless_crossovers": True}


def layers_for(session, rules=None) -> int:
    """1 or 2 conductors, from the Autoroute rules' layer_mode ("single",
    "two", or "auto": one when nothing is drawn on the 2nd conductor)."""
    R = rules if rules is not None else session.freerouting_rules()
    return 1 if session._single_layer_route(R) else 2


def load_settings(library) -> dict:
    out = dict(DEFAULTS)
    try:
        out.update({k: v for k, v in json.loads(library.tech_params.get(SETTINGS_KEY) or "{}").items()
                    if k in DEFAULTS})
    except (ValueError, TypeError, AttributeError):
        pass
    return out


def save_settings(library, settings: dict) -> dict:
    cur = load_settings(library)
    cur.update({k: v for k, v in (settings or {}).items() if k in DEFAULTS})
    library.tech_params[SETTINGS_KEY] = json.dumps(cur)
    return cur


# --- finding the router ---------------------------------------------------------

def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def router_jar():
    """The fork's executable jar (router/freerouting/build/libs)."""
    try:
        from ..io.app_settings import get_setting
        p = get_setting("hybrid_router_jar")
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    libs = os.path.join(_repo_root(), "router", "freerouting", "build", "libs")
    for name in ("freerouting-current-executable.jar", "freerouting-executable.jar"):
        p = os.path.join(libs, name)
        if os.path.isfile(p):
            return p
    return None


def router_command():
    """The command that runs HybridRouterCli: ``java -cp <jar>`` when a Java
    runtime is found, else a launcher made next to the installed Freerouting
    app (the Java runtime it bundles), else LayoutError."""
    jar = router_jar()
    if jar is None:
        raise LayoutError("the hybrid router isn't built -- build it in router\\freerouting "
                          "(gradlew executableJar, see router\\README.md)")
    java_setting = None
    fr = None
    try:
        from ..io.app_settings import get_setting
        java_setting = get_setting("java_path")
        fr = get_setting("freerouting_path")
    except Exception:
        pass
    from ..io.specctra import find_java
    j = find_java(java_setting)
    if not j:
        # a JDK HLayout set up for building the router (~/.hlayout/jdk-*)
        import glob
        for d in sorted(glob.glob(os.path.join(os.path.expanduser("~"), ".hlayout", "jdk*")),
                        reverse=True):
            for exe in ("java.exe", "java"):
                c = os.path.join(d, "bin", exe)
                if os.path.isfile(c):
                    j = c
                    break
            if j:
                break
    if j:
        return [j, "-cp", jar, MAIN_CLASS]
    # a jpackage Freerouting install: its launcher with a second .cfg runs
    # any main class on its bundled runtime
    if fr and os.path.isfile(fr) and fr.lower().endswith(".exe"):
        d = os.path.dirname(fr)
        if os.path.isdir(os.path.join(d, "runtime")) and os.path.isdir(os.path.join(d, "app")):
            exe = os.path.join(d, "hybridrouter.exe")
            cfg = os.path.join(d, "app", "hybridrouter.cfg")
            want = ("[Application]\napp.classpath=" + jar + "\napp.mainclass=" + MAIN_CLASS
                    + "\n\n[JavaOptions]\njava-options=-Dlog4j2.disableJndi=true\n")
            try:
                if not os.path.isfile(exe):
                    import shutil
                    shutil.copy(fr, exe)
                if not os.path.isfile(cfg) or open(cfg).read() != want:
                    with open(cfg, "w") as f:
                        f.write(want)
                return [exe]
            except OSError as e:
                raise LayoutError(f"can't set up the hybrid router launcher: {e}")
    raise LayoutError("no Java runtime for the hybrid router -- install Java 25, set it in "
                      "Setup > Freerouting..., or install Freerouting (it bundles one)")


# --- export -------------------------------------------------------------------------

def _pinned_boxes(library, cell_name, layers, xform=None, depth=0):
    """{pin: (x0, y0, x1, y1)} -- every numbered pad on ``layers`` of a cell
    (own shapes, numbered instances, nested cells), in parent coordinates."""
    out = {}
    cell = library.cells.get(cell_name)
    if cell is None or depth > 16:
        return out
    f = xform or (lambda p: p)

    def box(pts):
        q = [f(p) for p in pts]
        return (min(p[0] for p in q), min(p[1] for p in q), max(p[0] for p in q),
                max(p[1] for p in q))

    def has_layers(cn, d=0):
        c = library.cells.get(cn)
        return c is not None and d < 16 and (any(sh.layer in layers for sh in c.shapes) or
                                              any(has_layers(r.cell_name, d + 1) for r in c.srefs))

    for sh in cell.shapes:
        pin = getattr(sh, "pin", "")
        if pin and sh.layer in layers and isinstance(sh, (Rectangle, Polygon)):
            out.setdefault(str(pin), box(sh.points))
    for r in cell.srefs:
        g = _xf(r)
        comp = (lambda f, g: (lambda p: f(g(p))))(f, g)
        if getattr(r, "pin", ""):
            if has_layers(r.cell_name):
                b = library.cell_bbox(r.cell_name)
                if b:
                    q = [comp(p) for p in ((b[0], b[1]), (b[2], b[3]), (b[0], b[3]), (b[2], b[1]))]
                    out.setdefault(str(r.pin), (min(p[0] for p in q), min(p[1] for p in q),
                                                max(p[0] for p in q), max(p[1] for p in q)))
        else:
            for k, v in _pinned_boxes(library, r.cell_name, layers, comp, depth + 1).items():
                out.setdefault(k, v)
    return out


def _world_bbox(library, ref, layers=None):
    """World bbox of an instance's shapes (on ``layers`` only, if given)."""
    from ..core.maskops import layer_to_shapely_flattened
    child = library.cells.get(ref.cell_name)
    if child is None:
        return None
    f = _xf(ref)
    if layers is None:
        b = library.cell_bbox(ref.cell_name)
        if not b:
            return None
        pts = [f((b[0], b[1])), f((b[2], b[3])), f((b[0], b[3])), f((b[2], b[1]))]
    else:
        pts = []
        for L in layers:
            g = layer_to_shapely_flattened(library, child, L)
            if g is not None and not g.is_empty:
                b = g.bounds
                pts += [f((b[0], b[1])), f((b[2], b[3])), f((b[0], b[3])), f((b[2], b[1]))]
        if not pts:
            return None
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts),
            max(p[1] for p in pts))


def _part_layers(library, cell_name, depth=0):
    """Every layer a cell draws on (nested cells included)."""
    c = library.cells.get(cell_name)
    if c is None or depth > 16:
        return set()
    out = {sh.layer for sh in c.shapes}
    for r in c.srefs:
        out |= _part_layers(library, r.cell_name, depth + 1)
    return out


def part_boxes(session, cell, skip=()):
    """[(ref, (x0, y0, x1, y1))] -- the world outline of every placed part
    (an instance with a ref-des; the header and the substrate excepted)."""
    out = []
    for r in cell.srefs:
        if not r.label or r.label in skip or _HEADER_REF.match(r.label) \
                or _is_header(r.label, None, r.cell_name):
            continue
        b = _world_bbox(session.library, r)
        if b:
            out.append((r.label, b))
    return out


def _seg_hits_box(a, b, box, inset=1.0):
    """Does segment a-b pass over box (shrunk by ``inset``)?"""
    from shapely.geometry import LineString, box as _box
    x0, y0, x1, y1 = box
    if x1 - x0 <= 2 * inset or y1 - y0 <= 2 * inset:
        return False
    return LineString([a, b]).intersects(_box(x0 + inset, y0 + inset, x1 - inset, y1 - inset))


def _net(names, key):
    n = names.get(key) or ""
    return "" if n.lower().startswith("unconnected") else n


def export_design(session, cell_name: Optional[str] = None, layers: int = 1,
                  max_jumpers: int = 0, jumper_cost: float = 50.0,
                  crossover_cost: float = 10.0, grid: int = 0,
                  orthogonal: Optional[bool] = None, ripup_passes: int = 3,
                  exclude_nets=None, keep_existing: bool = False) -> tuple:
    """(design dict, mapping) -- see the module doc. ``layers`` 1 = one
    conductor, jumpers the only crossings; 2 = both conductors.
    ``orthogonal`` (default: the Autoroute rules' 90-degree routing) keeps
    the tracks horizontal and vertical; ``ripup_passes`` rip-up-and-reroute
    passes; ``exclude_nets`` (default: the Autoroute rules' "leave
    unrouted") are left out. Power nets (the rules' power_nets) are routed
    at the power width; with two conductors each takes its preferred
    direction (layer_directions) and a crossover is the design's via
    (via_spec). ``keep_existing``: the tracks, vias and jumpers already
    drawn stay -- the router joins on to them and routes only what is
    still open."""
    from ..io.techfile import (dielectric_layer_number, load_bond_rules, load_dielectric_rules, load_net_names,
                               load_resistor_geometry_rules)
    from .fanout import die_pads
    lib = session.library
    name = cell_name or session.current_cell_name
    cell = lib.get_cell(name)
    names = load_net_names(lib)
    R0 = session.freerouting_rules()
    if orthogonal is None:
        orthogonal = bool(R0.get("snap_90", True))
    if exclude_nets is None:
        exclude_nets = R0.get("exclude_nets") or []
    skip = {str(n).strip().upper() for n in exclude_nets if str(n).strip()}
    if skip:
        # a net left unrouted reaches the router as no net (an obstacle)
        names = {k: ("" if str(v).upper() in skip else v) for k, v in names.items()}
    blay_b = session._boundary_layer()
    sb = session._boundary_bbox(cell, blay_b) if blay_b is not None else None
    if not sb:
        raise LayoutError("no substrate outline -- draw it on the boundary layer (Setup > "
                          "Technology Properties, Route tab)")
    ox, oy = sb[0], sb[1]
    W, H = int(round(sb[2] - sb[0])), int(round(sb[3] - sb[1]))
    la, lb = session._route_layers()
    two = int(layers) >= 2
    route = {la, lb} if two else {la}
    R = session._rules_with_drc(session.freerouting_rules())
    br = load_bond_rules(lib)
    pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
    blay = int(br["layer"])
    rg = load_resistor_geometry_rules(lib)
    # the resistor material itself (the inks); the glaze only marks a part as
    # a printed resistor -- its keep-out is the ink between the terminals,
    # not the larger overglaze rectangle
    ink_only = {int(v) for v in (rg.get("ink_layers") or {}).values()}
    if isinstance(rg.get("resistor_layer"), int) and rg["resistor_layer"] >= 0:
        ink_only.add(rg["resistor_layer"])
    ink = set(ink_only)
    if isinstance(rg.get("glaze_layer"), int) and rg["glaze_layer"] >= 0:
        ink.add(rg["glaze_layer"])
    lname = {la: "COND1", lb: "COND2"}
    P = lambda x, y: {"x": int(round(x - ox)), "y": int(round(y - oy))}
    clr = int(round(float(R.get("clearance", 150))))
    width = int(round(float(R.get("signal_width", 300))))
    finger = float(R.get("bond_finger", 400) or 400)

    design = {"schemaVersion": 1, "name": name,
              "substrate": {"technology": "THICK_FILM", "material": "96% alumina",
                            "widthUm": W, "heightUm": H},
              "stack": {"layers": ([{"name": "COND1", "kind": "CONDUCTOR"}]
                                   + ([{"name": "DIEL1", "kind": "DIELECTRIC"},
                                       {"name": "COND2", "kind": "CONDUCTOR"}] if two else [])
                                   + [{"name": "RES", "kind": "RESISTOR"},
                                      {"name": "GLAZE", "kind": "OVERGLAZE"}])},
              "dies": [], "substratePads": [], "wires": [], "components": []}
    pads, wires = design["substratePads"], design["wires"]
    edge = W + H
    taken = set()
    terms = []                    # (terminal id, world x, y, layer, net)
    pre_connected = []            # groups of terminal ids that are one piece of copper
    used_boxes = []               # conductor rectangles exported as pads

    def add_pad(pid, net, box, role="EXTERNAL", layer=la):
        nonlocal edge
        pid = str(pid)
        while pid in taken:
            pid += "_"
        taken.add(pid)
        # a pad with no net (an unconnected header pin, a net left
        # unrouted) is still copper nothing may touch: a net of its own
        net = net or f"~NC_{pid}"
        x0, y0, x1, y1 = box
        pads.append({"id": pid, "net": net, "role": role, "position": P((x0 + x1) / 2, (y0 + y1) / 2),
                     "widthUm": max(1, int(round(x1 - x0))), "heightUm": max(1, int(round(y1 - y0))),
                     "layer": lname.get(layer, "COND1")})
        edge = min(edge, x0 - sb[0], y0 - sb[1], sb[2] - x1, sb[3] - y1)
        terms.append((pid, (x0 + x1) / 2, (y0 + y1) / 2, layer, net))
        used_boxes.append((layer, tuple(round(v) for v in box)))
        return pid

    die_refs = set()
    unbonded = []
    n_cell_bonds = 0              # die bonds drawn inside the die parts
    nofly = []                    # (ref, world box) no jumper may fly over
    for r in cell.srefs:
        if not r.label:
            continue
        dp = die_pads(lib, r.cell_name, pad_layers) if pad_layers else {}
        if not dp:
            continue
        die_refs.add(r.label)
        boxes = _pinned_boxes(lib, r.cell_name, set(pad_layers), _xf(r))
        db = _world_bbox(lib, r, pad_layers) or _world_bbox(lib, r)
        # numbered conductor pads in the die part: a pad numbered like a die
        # pad is that pad's bond finger, its bond drawn in the part (the
        # chip_wire DIE_* cells, a die fanned out in its own cell); any other
        # is a backside contact (a diode's cathode, a collector)
        backside, cell_fingers = {}, {}
        for lay in (la, lb):
            for pin, bx in _pinned_boxes(lib, r.cell_name, {lay}, _xf(r)).items():
                if pin in boxes:
                    cell_fingers.setdefault(pin, (bx, lay))
                elif lay in route:
                    backside.setdefault(pin, bx)
        die = {"refdes": r.label, "partName": r.cell_name, "origin": P(db[0], db[1]),
               "rotation": "R0", "widthUm": max(1, int(round(db[2] - db[0]))),
               "heightUm": max(1, int(round(db[3] - db[1]))),
               "attachKeepoutUm": 0 if backside else int(round(float(R.get("die_keepout", 200)))),
               "pads": []}
        for pin, b in sorted(boxes.items(), key=lambda kv: (len(kv[0]), kv[0])):
            die["pads"].append({"id": pin, "net": _net(names, f"{r.label}.{pin}"),
                                "position": {"x": int(round((b[0] + b[2]) / 2 - db[0])),
                                             "y": int(round((b[1] + b[3]) / 2 - db[1]))},
                                "widthUm": max(1, int(round(b[2] - b[0]))),
                                "heightUm": max(1, int(round(b[3] - b[1])))})
            if pin in cell_fingers:
                fbx, flay = cell_fingers[pin]
                # on the 2nd conductor only where it is routed to as such
                flay = flay if (two and flay == lb) else la
                fid = add_pad(f"F_{r.label}_{pin}", _net(names, f"{r.label}.{pin}"), fbx,
                              "BOND_FINGER", layer=flay)
                wires.append({"id": f"W_{r.label}_{pin}", "net": _net(names, f"{r.label}.{pin}"),
                              "from": {"kind": "DIE_PAD", "die": r.label, "pad": pin},
                              "to": {"kind": "SUBSTRATE_PAD", "pad": fid},
                              "spec": {"material": "GOLD",
                                       "diameterUm": max(1, int(round(float(br["width"]))))},
                              "fixed": True})
                n_cell_bonds += 1
                continue
            # its bond and finger, if it has them (Fan Out Die Bonds): fixed
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            found = session.find_wire_bond((cx, cy), layer=blay, cell_name=name,
                                           tol=max(b[2] - b[0], b[3] - b[1]) / 2 + 20)
            if found is None:
                if _net(names, f"{r.label}.{pin}"):
                    unbonded.append(f"{r.label}.{pin}")
                continue
            path, _balls = found
            a, e = tuple(path.points[0]), tuple(path.points[-1])
            far = e if math.hypot(a[0] - cx, a[1] - cy) <= math.hypot(e[0] - cx, e[1] - cy) else a
            fb = next((sh.bbox() for sh in cell.shapes
                       if sh.layer in route and isinstance(sh, (Rectangle, Polygon))
                       and not getattr(sh, "pin", "")
                       and sh.bbox()[0] <= far[0] <= sh.bbox()[2]
                       and sh.bbox()[1] <= far[1] <= sh.bbox()[3]
                       and (sh.bbox()[2] - sh.bbox()[0]) * (sh.bbox()[3] - sh.bbox()[1])
                       <= 4 * finger * finger), None)
            if fb is None:
                h = finger / 2
                fb = (far[0] - h, far[1] - h, far[0] + h, far[1] + h)
            fid = add_pad(f"F_{r.label}_{pin}", _net(names, f"{r.label}.{pin}"), fb, "BOND_FINGER")
            wires.append({"id": f"W_{r.label}_{pin}", "net": _net(names, f"{r.label}.{pin}"),
                          "from": {"kind": "DIE_PAD", "die": r.label, "pad": pin},
                          "to": {"kind": "SUBSTRATE_PAD", "pad": fid},
                          "spec": {"material": "GOLD",
                                   "diameterUm": max(1, int(round(float(br["width"]))))},
                          "fixed": True})
        # unnumbered conductor copper in the die part (a die-attach pad, a
        # seal ring): no net, but copper -- nothing may touch it, and the
        # spacing applies. On the 2nd conductor only when that is routed.
        xf_ = _xf(r)
        dcell = lib.cells.get(r.cell_name)
        for k_, shp in enumerate([sh for sh in (dcell.shapes if dcell else [])
                                  if sh.layer in (la, lb) and not getattr(sh, "pin", "")
                                  and isinstance(sh, (Rectangle, Polygon))]):
            if shp.layer == lb and not two:
                continue
            q = [xf_(pt) for pt in shp.points]
            ab = (min(p_[0] for p_ in q), min(p_[1] for p_ in q),
                  max(p_[0] for p_ in q), max(p_[1] for p_ in q))
            if shp.layer == la and any(not (ab[2] <= bb[0] or ab[0] >= bb[2] or ab[3] <= bb[1]
                                             or ab[1] >= bb[3]) for bb in backside.values()):
                continue                      # the backside contact's own pad
            add_pad(f"{r.label}_COPPER{k_}", None, ab, layer=shp.layer)
        for pin, b in backside.items():           # a diode's cathode, a collector
            # the whole attach pad is the terminal: a track lands on it
            # anywhere round the die (the die's box keeps other nets off,
            # not the pad's own net). It is not widened or split -- a 0.3 mm
            # track simply runs onto the pad's edge
            add_pad(f"{r.label}_{pin}",
                    _net(names, f"{r.label}.{pin}") or f"~NC_{r.label}_{pin}", b, layer=la)
        design["dies"].append(die)
        nofly.append((r.label, tuple(db)))

    for pin, b in io_pads(lib, cell, blay_b):
        add_pad(f"IO{pin}", _net(names, f"IO.{pin}"), b)

    for r in cell.srefs:
        if not r.label or r.label in die_refs:
            continue
        pins = _pinned_boxes(lib, r.cell_name, route, _xf(r))
        if not pins:
            continue
        if _HEADER_REF.match(r.label) or _is_header(r.label, None, r.cell_name):
            continue
        res = _world_bbox(lib, r, ink) if ink else None
        if res is not None and ink_only:
            res = _world_bbox(lib, r, ink_only) or res
        if len(pins) == 2:
            (pa, ba), (pb, bb) = sorted(pins.items(), key=lambda kv: (len(kv[0]), kv[0]))
            ca = ((ba[0] + ba[2]) / 2, (ba[1] + ba[3]) / 2)
            cb = ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2)
            horiz = abs(cb[0] - ca[0]) >= abs(cb[1] - ca[1])
            # the body across: a resistor's ink (not its glaze), else the part's whole
            # outline (an SMD inductor or capacitor is wider than its pads)
            acr = res or _world_bbox(lib, r, [l for l in _part_layers(lib, r.cell_name)
                                               if l not in route])
            # a printed resistor's body is just its ink across (the terminations
            # are wider); any other part spans its pads and its outline
            across = [] if res is not None else None
            if horiz:
                lo, hi = sorted([ba, bb], key=lambda b: b[0])
                bx0, bx1 = lo[2], hi[0]
                by0 = min(([ba[1], bb[1]] if across is None else []) + ([acr[1]] if acr else [ba[1]]))
                by1 = max(([ba[3], bb[3]] if across is None else []) + ([acr[3]] if acr else [ba[3]]))
            else:
                lo, hi = sorted([ba, bb], key=lambda b: b[1])
                by0, by1 = lo[3], hi[1]
                bx0 = min(([ba[0], bb[0]] if across is None else []) + ([acr[0]] if acr else [ba[0]]))
                bx1 = max(([ba[2], bb[2]] if across is None else []) + ([acr[2]] if acr else [ba[2]]))
            if bx1 - bx0 < 1:
                bx0, bx1 = bx0 - 0.5, bx0 + 0.5
            if by1 - by0 < 1:
                by0, by1 = by0 - 0.5, by0 + 0.5
            cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
            printed = res is not None
            # nothing -- no track, no jumper land -- goes under a part; with
            # "under_chips" a 1st-conductor track may pass under a chip part,
            # between its terminals (spacing to them still holds). Never a
            # crossover (its dielectric would lift the part), never under a
            # printed resistor
            under = bool(load_settings(lib).get("under_chips", False)) and not printed
            obstacle = (["COND2"] if two else []) if under else \
                (["COND1", "COND2"] if two else ["COND1"])

            def pin(b, p):
                return {"net": _net(names, f"{r.label}.{p}") or f"~NC_{r.label}.{p}",
                        "position": {"x": int(round((b[0] + b[2]) / 2 - cx)),
                                     "y": int(round((b[1] + b[3]) / 2 - cy))},
                        "widthUm": max(1, int(round(b[2] - b[0]))),
                        "heightUm": max(1, int(round(b[3] - b[1]))),
                        "layer": "COND1"}
            design["components"].append({
                "refdes": r.label, "kind": "PRINTED_RESISTOR" if printed else "CHIP",
                "centre": P(cx, cy), "rotation": "R0",
                "bodyLengthUm": max(1, int(round(bx1 - bx0))),
                "bodyWidthUm": max(1, int(round(by1 - by0))),
                "keepoutUm": 0, "obstacleLayers": obstacle,
                "pinA": pin(ba, pa), "pinB": pin(bb, pb)})
            for b, p, nm in ((ba, pa, "A"), (bb, pb, "B")):
                terms.append((f"{r.label}.{nm}", (b[0] + b[2]) / 2, (b[1] + b[3]) / 2, la,
                              _net(names, f"{r.label}.{p}") or f"~NC_{r.label}.{p}"))
            for b in (ba, bb):
                edge = min(edge, b[0] - sb[0], b[1] - sb[1], sb[2] - b[2], sb[3] - b[3])
            # a chip stands proud of the substrate, terminations and all; a
            # printed resistor's terminations are flat print
            if printed:
                nofly.append((r.label, (bx0, by0, bx1, by1)))
            else:
                nofly.append((r.label, (min(bx0, ba[0], bb[0]), min(by0, ba[1], bb[1]),
                                        max(bx1, ba[2], bb[2]), max(by1, ba[3], bb[3]))))
        else:
            for p, b in pins.items():
                add_pad(f"{r.label}_{p}", _net(names, f"{r.label}.{p}"), b)

    # -- the tracks, vias and jumpers already there (keep_existing) ----------
    fixed, joins, connected, kept_wires = [], [], [], 0
    from .iroute import live_locked
    locked = live_locked(session, name)

    def kept(sh):
        # keep_existing keeps everything; otherwise only the locked
        # interactive routes (IROUTE) stay as fixed copper
        return keep_existing or (sh.layer, *map(round, sh.bbox())) in locked
    if keep_existing or locked:
        tracer = session.net_tracer(cell_name=name)
        link = {}

        def find(a):
            while link.get(a, a) != a:
                a = link[a]
            return a

        def root(x, y, lay):
            n = tracer.node_at(x, y, prefer_layer=lay)
            return None if n is None else find(("n", tracer.dsu.find(n)))

        # a jumper already bonded joins the copper at its two ends
        die_boxes = [b for _r, b in nofly if _r in die_refs]
        for sh in cell.shapes:
            if isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2 and kept(sh):
                a, b = sh.points
                if any(d[0] <= q[0] <= d[2] and d[1] <= q[1] <= d[3] for d in die_boxes
                       for q in (a, b)):
                    continue                              # a die bond, not a jumper
                ra, rb = root(a[0], a[1], la), root(b[0], b[1], la)
                if ra is not None and rb is not None and ra != rb:
                    link[ra] = rb
                    kept_wires += 1
        by_root = {}
        tnet = {}
        for tid, x, y, lay, net in terms:
            tnet[tid] = net
            r0 = root(x, y, lay)
            if r0 is not None:
                by_root.setdefault(r0, []).append(tid)
        connected = [ids for ids in by_root.values() if len(ids) > 1]

        def add_fixed(lay, pts, w):
            r0 = root(pts[0][0], pts[0][1], lay)
            ids = by_root.get(r0) or []
            net = next((tnet[i] for i in ids if tnet.get(i)), "")
            join = next((i for i in ids if tnet.get(i) == net), "") if net else ""
            fixed.append({"net": net, "layer": lname[lay],
                          "points": [P(x, y) for x, y in pts], "widthUm": max(1, int(round(w)))})
            joins.append(join)

        for sh in cell.shapes:
            if sh.layer not in route or getattr(sh, "pin", "") or not kept(sh):
                continue
            if isinstance(sh, Path):
                pts = [tuple(q) for q in sh.points]
                pts = [q for i, q in enumerate(pts) if i == 0 or q != pts[i - 1]]
                if len(pts) >= 2:
                    add_fixed(sh.layer, pts, sh.width)
            elif isinstance(sh, (Rectangle, Polygon)):
                x0, y0, x1, y1 = sh.bbox()
                if (sh.layer, (round(x0), round(y0), round(x1), round(y1))) in used_boxes:
                    continue
                w, h = x1 - x0, y1 - y0
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                if w > h + 1:
                    add_fixed(sh.layer, [(x0 + h / 2, cy), (x1 - h / 2, cy)], h)
                elif h > w + 1:
                    add_fixed(sh.layer, [(cx, y0 + w / 2), (cx, y1 - w / 2)], w)
                else:
                    add_fixed(sh.layer, [(cx, cy), (cx + 1, cy)], min(w, h))

    power = {str(n).strip().upper() for n in (R.get("power_nets") or []) if str(n).strip()}
    pwidth = int(round(float(R.get("power_width", width))))
    all_nets = {t[4] for t in terms if t[4]}
    net_widths = {n: pwidth for n in all_nets if n.upper() in power and pwidth > width}
    dirs = str(R.get("layer_directions", "off")).lower()
    directions = ({"hv": ["H", "V"], "vh": ["V", "H"]}.get(dirs, []) if two else [])
    sig, pwr = session.via_spec(False, R), session.via_spec(True, R)
    via_keep = int(round(max(sig["pad"], sig["window"])))
    pwr_keep = int(round(max(pwr["pad"], pwr["window"])))
    net_windows = {n: pwr_keep for n in all_nets if n.upper() in power and pwr_keep > via_keep}
    keepouts = {}
    local_keepouts = []
    if True:
        # Where the dielectric will be open the two conductors aren't
        # insulated: the 2nd may not go there (the band outside the
        # dielectric's boundary, where the I/O pads are; a resistor's
        # keep-out; any other hole drawn on the dielectric layer). The
        # same boundary and holes as generate_dielectric().
        try:
            from shapely.ops import unary_union
            from ..core.maskops import layer_geoms_flattened, layer_to_shapely_flattened
            drules = load_dielectric_rules(lib)
            dlay = int(drules.get("layer", -1))
        except Exception:
            dlay = -1
        if dlay >= 0:
            dclr = float(drules.get("clearance", 0) or 0)
            vmax = max(sig["window"], pwr["window"]) + 2
            inputs = [g for g in layer_geoms_flattened(lib, cell, dlay, datatype=0)
                      if not (abs((g.bounds[2] - g.bounds[0]) - (g.bounds[3] - g.bounds[1])) <= 2
                              and g.bounds[2] - g.bounds[0] <= vmax)]       # not a via window
            boundary, holes = None, list(inputs)
            if inputs:
                biggest = max(inputs, key=lambda g: g.area)
                rest = [g for g in inputs if g is not biggest]
                if not rest:
                    boundary, holes = biggest, []
                else:
                    ru = unary_union(rest)
                    if ru.area == 0 or biggest.intersection(ru).area / ru.area >= 0.95:
                        boundary, holes = biggest, rest
            fill = boundary if boundary is not None else session._io_ring_box(cell)
            rects = []
            if fill is not None and two:
                fb = fill.bounds
                fb = (max(fb[0], sb[0]), max(fb[1], sb[1]), min(fb[2], sb[2]), min(fb[3], sb[3]))
                rects += [(sb[0], sb[1], sb[2], fb[1]), (sb[0], fb[3], sb[2], sb[3]),
                          (sb[0], fb[1], fb[0], fb[3]), (fb[2], fb[1], sb[2], fb[3])]
            for src in (drules.get("keepout_layers") or []):
                try:
                    g = layer_to_shapely_flattened(lib, cell, lib.layers.resolve(src))
                except Exception:
                    continue
                if g is not None and not g.is_empty:
                    holes += list(getattr(g, "geoms", [g]))
            hole_rects = []
            for g in holes:
                b = g.bounds
                hole_rects.append((b[0] - dclr, b[1] - dclr, b[2] + dclr, b[3] + dclr))
            rects += hole_rects

            def _loc(rs):
                return [[int(math.floor(r[0] - ox)), int(math.floor(r[1] - oy)),
                         int(math.ceil(r[2] - ox)), int(math.ceil(r[3] - oy))]
                        for r in rs if r[2] - r[0] > 0 and r[3] - r[1] > 0]
            if two:
                keepouts["COND2"] = _loc(rects)
            # the shape router prints LOCAL dielectric strips, not a full fill:
            # the band outside the fill boundary means nothing to it, only the
            # holes do (each resistor's keep-out -- its ink between the
            # terminals, oversized -- and any keep-out layer)
            local_keepouts = _loc(hole_rects)
    edge_clr = int(max(0, min(clr, math.floor(edge)))) if edge < W + H else clr
    design["routing"] = {"routingLayers": ["COND1", "COND2"] if two else ["COND1"],
                         # jumpers are for one-conductor designs: under the
                         # dielectric of a two-conductor one a land can't be bonded
                         "jumpersAllowed": not two, "jumperCost": float(jumper_cost),
                         "crossoverCost": float(crossover_cost),
                         "maxJumpers": int(max_jumpers), "gridUm": int(grid),
                         "orthogonal": bool(orthogonal), "ripupPasses": int(max(0, ripup_passes)),
                         "netWidths": net_widths, "fixedTraces": fixed, "fixedJoins": joins,
                         "connected": pre_connected + connected, "directions": directions,
                         "netWindows": net_windows, "keepouts": keepouts,
                         "againstDirectionCost": max(1.0, float(R.get("against_direction_cost",
                                                                      2.5) or 2.5))}
    XO = load_settings(lib)
    design["routing"].update(crossoverDielSideUm=max(0.0, float(XO["xo_diel_side"])),
                             crossoverDielGapUm=max(0.0, float(XO["xo_diel_gap"])),
                             crossoverContactUm=max(0.0, float(XO["xo_contact"])))
    design["rules"] = {
        "conductor": {"minLineUm": width, "minSpaceUm": clr, "edgeClearanceUm": edge_clr,
                      # a crossover is the design's one via: keep its whole
                      # footprint (pad or dielectric window, the larger) clear
                      "windowMinUm": via_keep, "windowEnclosureUm": 0},
        "bondWire": {"minLengthUm": int(br["min_length"]), "maxLengthUm": int(br["max_length"]),
                     "dieToFingerMinUm": 0, "dieToFingerMaxUm": int(br["max_length"]),
                     "maxAngleDeg": float(session._hybrid_bond_rules().get("angle", 45.0))},
        "jumper": {"minLengthUm": max(int(br["min_length"]), 500),
                   "maxLengthUm": min(int(br["max_length"]), 3000)},
        "pads": {"fingerWidthUm": max(250, width), "fingerLengthUm": max(400, width),
                 "jumperLandUm": max(200, width)},
    }
    local_diel = dielectric_layer_number(lib)   # for local crossovers (printed jumpers), any mode
    diel = local_diel if two else -1
    mapping = {"local_keepouts": local_keepouts, "cell": name, "origin": [ox, oy], "layers": {"COND1": la, "COND2": lb},
               "dielectric": diel, "local_diel": local_diel, "bond_layer": blay,
               "full_dielectric": bool(two and diel >= 0
                                       and load_settings(lib).get("full_dielectric")),
               "pads": [p["id"] for p in pads], "wires": [w["id"] for w in wires],
               "unbonded": unbonded, "bond_width": int(round(float(br["width"]))),
               "cell_bonds": n_cell_bonds,
               "nofly": nofly, "keep_existing": bool(keep_existing), "locked": len(locked),
               "kept": {"tracks": len(fixed), "joined": len(connected), "jumpers": kept_wires},
               "power_nets": sorted(n for n in all_nets if n.upper() in power),
               "via": {"signal": sig, "power": pwr},
               "ball": int(round(float(br["pad"])))}
    return design, mapping


# --- run ----------------------------------------------------------------------------

def run_router(design: dict, out_dir: Optional[str] = None, force: bool = True,
               timeout: Optional[float] = 600, on_line=None, cancel=None) -> tuple:
    """Write ``design`` and run HybridRouterCli. Returns (exit code, routed
    dict or None, output lines, paths)."""
    from ..io.specctra import run_freerouting
    d = out_dir or tempfile.mkdtemp(prefix="hlayout_hybrid_")
    os.makedirs(d, exist_ok=True)
    base = os.path.join(d, (design.get("name") or "design").replace(" ", "_"))
    inp, out = base + ".hybrid.json", base + ".routed.json"
    with open(inp, "w", encoding="utf-8") as f:
        json.dump(design, f, indent=1)
    cmd = router_command() + [inp, out] + (["--force"] if force else [])
    code, tail = run_freerouting(cmd, out, timeout=timeout, on_line=on_line, cancel=cancel)
    routed = None
    if os.path.isfile(out):
        with open(out, encoding="utf-8") as f:
            routed = json.load(f)
    return code, routed, tail, {"input": inp, "output": out}


# --- apply --------------------------------------------------------------------------

def _pt(q):
    return (float(q["x"]), float(q["y"])) if isinstance(q, dict) else (float(q[0]), float(q[1]))


def ortho_strip(bridge, diel_w: float, gap: float, land: float):
    """The local dielectric under a COND2 crossover as ONE polygon with every
    edge horizontal or vertical (90-degree corners, inside and out).
    ``bridge`` = the COND2 centre line (axis-aligned legs; contact squares of
    side ``land`` centred on its two ends). The line is first trimmed by
    land/2 + gap ALONG ITS LENGTH at each end (so a short last leg can't fold
    the strip back over a contact), then each leg is grown by diel_w/2 either
    side; at a bend the legs run on by diel_w/2 so the corner is filled
    square; the two trimmed ends are flush. Returns [(x, y), ...] or None
    when nothing is left (a bridge no longer than land + 2 * gap) or a leg
    is slanted."""
    import math as _m
    from shapely.geometry import box
    from shapely.ops import unary_union
    pts = [tuple(map(float, p)) for p in bridge]
    pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
    if len(pts) < 2:
        return None
    if any(abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6 for a, b in zip(pts, pts[1:])):
        return None                                  # a slanted leg: not ours to square
    d = land / 2.0 + gap

    def cut(seq):
        left = d
        for i in range(1, len(seq)):
            (x0, y0), (x1, y1) = seq[i - 1], seq[i]
            sl = _m.hypot(x1 - x0, y1 - y0)
            if sl > left:
                f = left / sl
                return [(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f)] + list(seq[i:])
            left -= sl
        return []
    total = sum(_m.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
    if total <= 2 * d:
        return None
    ends = (pts[0], pts[-1])
    pts = cut(cut(pts)[::-1])[::-1] if d > 0 else pts
    # drop collinear corners: a straight run kept as two legs is not a bend
    q = [pts[0]]
    for k in range(1, len(pts) - 1):
        a, b, c = q[-1], pts[k], pts[k + 1]
        if abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])) < 1e-6:
            continue
        q.append(b)
    q.append(pts[-1])
    pts = [p for i, p in enumerate(q) if i == 0 or p != q[i - 1]]
    if len(pts) < 2:
        return None
    h = diel_w / 2.0
    n = len(pts) - 1
    rects = []
    for i, ((x0, y0), (x1, y1)) in enumerate(zip(pts, pts[1:])):
        horiz = abs(y1 - y0) < 1e-6
        a, b = (x0, x1) if horiz else (y0, y1)
        sgn = 1.0 if b >= a else -1.0
        a2 = a if i == 0 else a - sgn * h            # trimmed ends flush,
        b2 = b if i == n - 1 else b + sgn * h        # bends run on into the corner
        lo, hi = min(a2, b2), max(a2, b2)
        if hi - lo <= 0:
            continue
        c = y0 if horiz else x0
        rects.append(box(lo, c - h, hi, c + h) if horiz else box(c - h, lo, c + h, hi))
    if not rects:
        return None
    g = unary_union(rects)
    if d > 0:
        # each contact and its gap stay bare whatever the leg lengths: a leg
        # next to a short end leg, grown sideways, would otherwise run back
        # over the contact (the joint would be under dielectric -- open)
        for (ex, ey) in ends:
            g = g.difference(box(ex - d, ey - d, ex + d, ey + d))
    g = g.simplify(0.5, preserve_topology=True)
    if g.geom_type == "MultiPolygon":
        g = max(g.geoms, key=lambda q: q.area)      # the part under the bridge's middle
    if g.is_empty or g.geom_type != "Polygon":
        return None
    return [(int(round(x)), int(round(y))) for x, y in list(g.exterior.coords)[:-1]]


def split_tight_corners(cell, tracks, clearance: float, layers) -> int:
    """At every corner of ``tracks`` (round-capped Paths) whose mitred
    outside corner comes within ``clearance`` of other copper on its layer
    (copper not touching the track: another net), split the track into two
    legs there: their round ends overlap into a round corner, as the router
    planned it. Returns how many corners were split."""
    from shapely.geometry import LineString
    from ..core.maskops import shape_to_shapely
    from ..core.shapes import PathCap
    rnd = {PathCap.ROUND, "round"}
    todo = [t for t in tracks if getattr(t, "cap", None) in rnd and len(t.points) >= 3]
    if not todo:
        return 0
    geoms = {}
    for sh in cell.shapes:
        if sh.layer in layers:
            try:
                g = shape_to_shapely(sh)
            except Exception:
                g = None
            if g is not None and not g.is_empty:
                geoms[id(sh)] = (sh, g)
    n = 0
    for tr in todo:
        pts = [tuple(p) for p in tr.points]
        hw = tr.width / 2.0
        own = LineString(pts).buffer(hw)
        reach = own.buffer(clearance + hw)
        foreign = [g for sid, (sh, g) in geoms.items()
                   if sh is not tr and sh.layer == tr.layer and g.intersects(reach)
                   and not g.intersects(own.buffer(1.0))]
        if not foreign:
            continue
        cuts = []
        for k in range(1, len(pts) - 1):
            leg = LineString(pts[k - 1:k + 2])
            corner = leg.buffer(hw, cap_style="flat", join_style="mitre").difference(
                leg.buffer(hw, cap_style="flat"))
            if corner.area > 1.0 and any(corner.distance(f) < clearance - 0.5 for f in foreign):
                cuts.append(k)
        if not cuts:
            continue
        i = next(j for j, sh in enumerate(cell.shapes) if sh is tr)
        pieces, start = [], 0
        for k in cuts + [len(pts) - 1]:
            pieces.append(pts[start:k + 1])
            start = k
        new = [type(tr)(layer=tr.layer, points=pc, width=tr.width, cap=tr.cap,
                        datatype=getattr(tr, "datatype", 0)) for pc in pieces if len(pc) >= 2]
        cell.shapes[i:i + 1] = new
        n += len(cuts)
    return n


def apply_routed(session, routed: dict, mapping: dict, remove_existing: bool = True) -> dict:
    """Draw the router's result into the cell (one undo step): see the
    module doc. Returns counts and the router's stats / unrouted list."""
    lib = session.library
    cell = lib.get_cell(mapping["cell"])
    ox, oy = mapping["origin"]
    L = dict(mapping["layers"])
    la, lb = L["COND1"], L["COND2"]
    diel = mapping.get("dielectric", -1)
    blay = mapping["bond_layer"]
    design = routed.get("design") or {}
    W = lambda q: (round(_pt(q)[0] + ox), round(_pt(q)[1] + oy))
    from ..core.shapes import PathCap
    try:
        cap = PathCap(str(session.freerouting_rules().get("track_cap", "round")).lower()).value
    except (ValueError, Exception):
        cap = "round"
    added = []
    st = {"traces": 0, "windows": 0, "pads": 0, "jumper_lands": 0, "fingers": 0,
          "bonds": 0, "jumpers": 0, "crossovers": 0, "removed_tracks": 0}
    with session._batch():
        # take out the old tracks and what the last Hybrid Route added
        try:
            old = json.loads(lib.tech_params.get(ADDED_KEY) or "{}")
        except ValueError:
            old = {}
        keeping = bool(mapping.get("keep_existing")) or not remove_existing
        remove_existing = not keeping
        old_sigs = set() if keeping else {tuple(x) for x in (old.get(mapping["cell"]) or [])}
        if keeping:
            added.extend(tuple(x) for x in (old.get(mapping["cell"]) or []))
        from .iroute import live_locked
        locked = live_locked(session, mapping["cell"])
        keep = []
        for sh in cell.shapes:
            sig = (sh.layer, *map(round, sh.bbox()))
            if sig in locked:                 # an interactive route: locked
                keep.append(sh)
                continue
            if sig in old_sigs:
                continue
            if remove_existing and isinstance(sh, Path) and sh.layer in (la, lb) \
                    and not getattr(sh, "pin", ""):
                st["removed_tracks"] += 1
                continue
            keep.append(sh)
        cell.shapes[:] = keep

        def rect(layer, cx, cy, w, h):
            s = cell.add_rectangle(layer, round(cx - w / 2), round(cy - h / 2),
                                   round(cx + w / 2), round(cy + h / 2))
            added.append((s.layer, *map(round, s.bbox())))

        known = set(mapping.get("pads") or [])
        knownw = set(mapping.get("wires") or [])
        pads = {p["id"]: p for p in design.get("substratePads") or []}
        # a jumper may not fly over a part (or a die): refuse it, its lands
        # and the track stubs to them -- its net is left unrouted
        parts = [(ref, tuple(b)) for ref, b in (mapping.get("nofly") or [])] \
            or part_boxes(session, cell)
        refused, refused_pads = [], set()
        for w in design.get("wires") or []:
            f, t = w.get("from") or {}, w.get("to") or {}
            if w.get("id") in knownw or f.get("kind") != "SUBSTRATE_PAD" \
                    or t.get("kind") != "SUBSTRATE_PAD":
                continue
            pa, pb = pads.get(f.get("pad")), pads.get(t.get("pad"))
            if not pa or not pb:
                continue
            a, b = W(pa["position"]), W(pb["position"])
            hit = next((ref for ref, box in parts if _seg_hits_box(a, b, box)), None)
            if hit:
                refused.append({"wire": w.get("id"), "net": w.get("net") or "", "over": hit})
                refused_pads |= {f.get("pad"), t.get("pad")}
        stub_ends = {W(pads[p]["position"]) for p in refused_pads if p in pads}

        drawn_tracks = []
        for t in routed.get("traces") or []:
            pts = [W(q) for q in t.get("points") or []]
            pts = [q for i, q in enumerate(pts) if i == 0 or q != pts[i - 1]]
            if len(pts) < 2 or pts[0] in stub_ends or pts[-1] in stub_ends:
                continue
            drawn_tracks.append(cell.add_path(L.get(t.get("layer"), la), pts,
                                              int(t.get("widthUm") or 300), cap=cap))
            st["traces"] += 1
        vias = mapping.get("via") or {}
        pnets = {n.upper() for n in (mapping.get("power_nets") or [])}
        for wdw in routed.get("windows") or []:
            # a crossover is drawn as the design's one via (via_spec): the
            # conductor pad on both layers and its dielectric window
            x, y = W(wdw.get("position"))
            spec = vias.get("power" if str(wdw.get("net") or "").upper() in pnets else "signal") or {}
            pad = int(round(spec.get("pad") or wdw.get("padUm") or 0))
            for key in ("fromLayer", "toLayer"):
                rect(L.get(wdw.get(key), la), x, y, pad, pad)
            if diel is not None and diel >= 0:
                o = int(round(spec.get("window") or wdw.get("openingUm") or 0))
                rect(diel, x, y, o, o)
            st["windows"] += 1
        # printed-jumper crossovers: a COND2 bridge with a local dielectric strip
        # (its ends inset so the up-vias contact COND1) -- see shape_router
        ld = mapping.get("local_diel", diel)

        def _inset(pts, d):
            """``pts`` trimmed by ``d`` along its length at each end (not just
            the end segments, so a short last leg can't fold the strip back);
            [] when the line is no longer than 2d."""
            import math as _m
            if len(pts) < 2 or d <= 0:
                return list(pts)

            def cut(seq):
                left = d
                for i in range(1, len(seq)):
                    (x0, y0), (x1, y1) = seq[i - 1], seq[i]
                    sl = _m.hypot(x1 - x0, y1 - y0)
                    if sl > left:
                        f = left / sl
                        return [(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f)] + list(seq[i:])
                    left -= sl
                return []
            total = sum(_m.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
                        for i in range(1, len(pts)))
            if total <= 2 * d:
                return []
            out = cut(list(pts))
            out = cut(out[::-1])[::-1]
            return [(round(x), round(y)) for x, y in out]
        for c in routed.get("crossovers") or []:
            cw = max(1, int(c.get("widthUm") or 0))
            dw = max(cw, int(c.get("dielWidthUm") or cw + 600))
            bpts = [W(q) for q in c.get("bridge") or []]
            bpts = [q for i, q in enumerate(bpts) if i == 0 or q != bpts[i - 1]]
            if len(bpts) < 2:
                continue
            spec = vias.get("power" if str(c.get("net") or "").upper() in pnets else "signal") or {}
            # the land the router cleared (landUm); older results: the via pad
            vp = int(round(c.get("landUm") or spec.get("pad") or cw))
            for end in (bpts[0], bpts[-1]):
                rect(la, end[0], end[1], vp, vp)          # COND1 up-via pad
                rect(lb, end[0], end[1], vp, vp)          # COND2 up-via pad
            if ld is not None and ld >= 0:
                # flush ends dielGapUm short of each contact: the contacts and
                # the gap stay bare; everything the bridge crosses -- which the
                # router kept clear of that bare end -- is under dielectric
                # one polygon, every edge at 90 degrees (a wide path's joins
                # would bevel). The FILL datatype: datatype 0 on the
                # dielectric layer means a via window (an opening), which would
                # short the bridge to every COND1 track it crosses (core.nettrace)
                poly = ortho_strip(bpts, dw, int(c.get("dielGapUm") or 0), vp)
                if poly is not None:
                    s = cell.add_polygon(ld, poly, datatype=session.DIELECTRIC_FILL_DATATYPE)
                    added.append((s.layer, *map(round, s.bbox())))
                else:
                    dpts = _inset(bpts, vp / 2 + int(c.get("dielGapUm") or 0))
                    if len(dpts) >= 2:                # a slanted bridge (45-degree routing)
                        s = cell.add_path(ld, dpts, dw, cap="flush",
                                          datatype=session.DIELECTRIC_FILL_DATATYPE)
                        added.append((s.layer, *map(round, s.bbox())))
            s = cell.add_path(lb, bpts, cw, cap=cap)      # COND2 bridge
            added.append((s.layer, *map(round, s.bbox())))
            st["crossovers"] += 1
        for pid, p in pads.items():
            if pid in known or pid in refused_pads:
                continue
            x, y = W(p["position"])
            rect(L.get(p.get("layer"), la), x, y, int(p["widthUm"]), int(p["heightUm"]))
            st["pads"] += 1
            if p.get("role") == "JUMPER_LAND":
                st["jumper_lands"] += 1
            elif p.get("role", "BOND_FINGER") == "BOND_FINGER":
                st["fingers"] += 1
        dies = {d["refdes"]: d for d in design.get("dies") or []}

        def end(e):
            if e.get("kind") == "DIE_PAD":
                d = dies.get(e.get("die"))
                if d is None:
                    return None
                p = next((q for q in d.get("pads") or [] if str(q.get("id")) == str(e.get("pad"))), None)
                if p is None:
                    return None
                dx, dy = _pt(d["origin"])
                px, py = _pt(p["position"])
                return (round(dx + px + ox), round(dy + py + oy))
            p = pads.get(e.get("pad"))
            return W(p["position"]) if p else None

        r_ball = max(1, int(mapping.get("ball") or 100) // 2)
        refused_ids = {x["wire"] for x in refused}
        for w in design.get("wires") or []:
            if w.get("id") in knownw or w.get("id") in refused_ids:
                continue
            a, b = end(w.get("from") or {}), end(w.get("to") or {})
            if a is None or b is None or a == b:
                continue
            for c in (a, b):
                s = cell.add_circle(blay, c, r_ball, segments=16)
                added.append((s.layer, *map(round, s.bbox())))
            s = cell.add_path(blay, [a, b], max(1, int(mapping.get("bond_width") or 30)), cap="round")
            added.append((s.layer, *map(round, s.bbox())))
            jumper = (w.get("from") or {}).get("kind") == "SUBSTRATE_PAD" and \
                (w.get("to") or {}).get("kind") == "SUBSTRATE_PAD"
            st["jumpers" if jumper else "bonds"] += 1
        st["refused_jumpers"] = refused
        # a GDS path's corners are mitred, the routers plan them round: a
        # corner whose mitre comes too near other copper is split into two
        # round-ended legs (a round corner -- what the router planned)
        try:
            clr = float(session._rules_with_drc(session.freerouting_rules()).get("clearance", 150))
            st["corners_rounded"] = split_tight_corners(cell, drawn_tracks, clr, (la, lb))
        except Exception as e:                       # never lose the route over it
            st["corners_rounded"] = {"error": str(e)}
        old[mapping["cell"]] = added
        lib.tech_params[ADDED_KEY] = json.dumps(old)
        if diel is not None and diel >= 0 and st["windows"]:
            try:
                session.generate_dielectric(cell_name=mapping["cell"])
            except Exception:
                pass
    session._notify()
    st["stats"] = routed.get("stats") or {}
    st["unrouted"] = routed.get("unrouted") or []
    st["issues"] = routed.get("issues") or []
    st["cell"] = mapping["cell"]
    return st


def unroute(session, cell_name: Optional[str] = None, keep_locked: bool = False) -> dict:
    """Take the routing out and go back to the SLI (one undo step): every
    track (an unpinned path on either conductor) and everything Hybrid Route
    drew for its crossovers and jumpers -- the via / jumper lands, the local
    dielectric strips, the jumper bonds. Pads, parts, die bonds and anything
    with a pin stay. Vias drawn flat in the cell by any router (Freerouting
    included) go too: a square pad on both conductors at one centre, with no
    pin, and its window on the dielectric layer. Returns {"tracks", "added",
    "vias"} -- how many of each went."""
    lib = session.library
    name = cell_name or session.current_cell_name
    cell = lib.get_cell(name)
    la, lb = session._route_layers()
    try:
        old = json.loads(lib.tech_params.get(ADDED_KEY) or "{}")
    except ValueError:
        old = {}
    sigs = {tuple(x) for x in (old.get(name) or [])}
    out = {"tracks": 0, "added": 0, "vias": 0}
    # flat vias (any router's): the pads on both conductors and the window
    from ..io.specctra import find_vias
    from ..io.techfile import dielectric_layer_number
    vsites = {(x, y) for x, y, _w in find_vias(cell, (la, lb))}
    diel = dielectric_layer_number(lib)

    def via_part(sh):
        if getattr(sh, "pin", "") or sh.layer not in (la, lb, diel) or hasattr(sh, "width") \
                or getattr(sh, "datatype", 0) != 0:
            return False
        x0, y0, x1, y1 = sh.bbox()
        if abs((x1 - x0) - (y1 - y0)) > max(2, 0.02 * (x1 - x0)) or x1 - x0 > 5000:
            return False
        return (round((x0 + x1) / 2), round((y0 + y1) / 2)) in vsites
    from .iroute import live_locked
    locked = live_locked(session, name)
    out["locked_kept"] = 0
    out["interactive"] = 0
    with session._batch():
        keep = []
        for sh in cell.shapes:
            if (sh.layer, *map(round, sh.bbox())) in locked:
                if keep_locked:
                    out["locked_kept"] += 1      # an interactive route: kept
                    keep.append(sh)
                else:
                    out["interactive"] += 1      # Unroute All: it goes too
                continue
            if (sh.layer, *map(round, sh.bbox())) in sigs:
                out["added"] += 1
                continue
            if vsites and via_part(sh):
                out["vias"] += sh.layer == la
                continue
            if isinstance(sh, Path) and sh.layer in (la, lb) and not getattr(sh, "pin", ""):
                out["tracks"] += 1
                continue
            keep.append(sh)
        cell.shapes[:] = keep
        # what a crossover leaves when it isn't on the Hybrid Route list any
        # more (an interactive route, a clean-up that moved it, a design
        # saved part-way): its local dielectric strip and COND2 lands
        out["strips"], out["lands"] = _drop_crossover_leftovers(session, cell, la, lb, diel)
        old.pop(name, None)
        lib.tech_params[ADDED_KEY] = json.dumps(old)
        if not keep_locked:
            from .iroute import _save_locked, _save_routes
            _save_locked(lib, name, set())
            _save_routes(lib, name, {})
    session._notify()
    return out


def _drop_crossover_leftovers(session, cell, la, lb, diel) -> tuple:
    """After the tracks are out: every local dielectric strip (a fill-datatype
    shape on the dielectric layer, narrow one way) with no 2nd-conductor
    copper over it, and every small unpinned 2nd-conductor land (a crossover
    contact, 1 mm across at most) that no copper on that layer touches and no
    wire bond lands on, are taken out. Returns (strips, lands) removed."""
    from shapely.geometry import box
    from shapely.ops import unary_union
    from ..core.maskops import shape_to_shapely
    if lb is None or lb == la:
        return 0, 0
    fill = getattr(session, "DIELECTRIC_FILL_DATATYPE", None)
    try:
        blay = session._bond_layer()
    except Exception:
        blay = -1
    ends = [tuple(p) for sh in cell.shapes
            if isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2 for p in sh.points]

    def small_land(sh):
        if not isinstance(sh, (Rectangle, Polygon)) or sh.layer != lb or getattr(sh, "pin", ""):
            return False
        x0, y0, x1, y1 = sh.bbox()
        if x1 - x0 > 1000 or y1 - y0 > 1000:
            return False
        return not any(x0 - 2 <= p[0] <= x1 + 2 and y0 - 2 <= p[1] <= y1 + 2 for p in ends)
    lands = [sh for sh in cell.shapes if small_land(sh)]
    others = [g for g in (shape_to_shapely(sh) for sh in cell.shapes
                          if sh.layer == lb and not any(sh is l_ for l_ in lands))
              if g is not None]
    c2 = unary_union(others) if others else None
    lone = {id(sh) for sh in lands
            if c2 is None or shape_to_shapely(sh) is None
            or shape_to_shapely(sh).distance(c2) > 1}
    strips = set()
    if diel is not None and diel >= 0 and fill is not None:
        for sh in cell.shapes:
            if sh.layer != diel or getattr(sh, "datatype", 0) != fill:
                continue
            g = shape_to_shapely(sh)
            if is_strip(g) and (c2 is None or not g.intersects(c2)):
                strips.add(id(sh))
    if lone or strips:
        cell.shapes[:] = [sh for sh in cell.shapes if id(sh) not in lone and id(sh) not in strips]
    return len(strips), len(lone)


def is_strip(g, max_width: float = 1500.0) -> bool:
    """A local crossover dielectric strip: narrow everywhere, whatever its
    outline -- straight, L or U shaped where the bridge bends. The mean width
    2*area/perimeter is the strip width for a thin shape; a dielectric block
    drawn over an area is far wider."""
    if g is None or g.is_empty or g.length <= 0:
        return False
    return 2.0 * g.area / g.length < max_width


def unrouted_text(u) -> str:
    """One line for an unrouted connection, whatever shape the router gives."""
    if isinstance(u, dict):
        net = u.get("net") or "?"
        a, b = u.get("from"), u.get("to")
        f = lambda e: (f"{e.get('die') + '.' if e.get('die') else ''}{e.get('pad') or ''}"
                       if isinstance(e, dict) else str(e))
        return f"{net}: {f(a)} - {f(b)}" if a or b else net + (f" ({u.get('reason')})" if u.get("reason") else "")
    return str(u)


def finish(session, cell_name, shorten=None, dejog=None, orthogonal=None,
           via_optimize=None, layers: int = 1, progress=None) -> dict:
    """The clean-ups after a route: with two conductors take out every
    crossover that can go (optimize_vias), then shorten tracks and remove
    jogs (default: as the Autoroute rules say), keeping out from under
    every part and, with 90-degree routing, square. Returns their reports."""
    R = session.freerouting_rules()
    shorten = R.get("shorten_tracks", True) if shorten is None else shorten
    dejog = R.get("remove_jogs", True) if dejog is None else dejog
    via_optimize = R.get("via_optimize", True) if via_optimize is None else via_optimize
    over = {"keepout_bodies": True}
    if orthogonal is not None:
        over["snap_90"] = bool(orthogonal)
    out = {}
    if via_optimize and int(layers) >= 2:
        try:
            out["vias"] = session.optimize_vias(cell_name=cell_name, layer_mode="two", **over)
        except Exception as e:
            out["vias"] = {"error": str(e)}
    if shorten:
        try:
            out["shorten"] = session.shorten_tracks(cell_name=cell_name, **over)
        except Exception as e:
            out["shorten"] = {"error": str(e)}
    if dejog:
        try:
            out["dejog"] = session.remove_jogs(cell_name=cell_name, **over)
        except Exception as e:
            out["dejog"] = {"error": str(e)}
    return out


def tidy(session, cell_name, dejog=None, orthogonal=None, clearance=None) -> dict:
    """_tidy (below), then the router's end-to-end track pieces joined into
    one Path each (jointracks), so a run is one trace to edit."""
    out = _tidy(session, cell_name, dejog, orthogonal, clearance)
    try:
        from .jointracks import join_tracks
        j = join_tracks(session, cell_name, clearance=clearance)
        out["joined"] = j["joined"]
    except Exception as e:                          # never lose the route over it
        out["joined"] = {"error": str(e)}
    return out


def _tidy(session, cell_name, dejog=None, orthogonal=None, clearance=None) -> dict:
    """The clean-up after a PathFinder / shape-router route: shorten the
    tracks -- each on its own conductor, no vias added or taken away (the
    via clean-up doesn't understand the local crossovers; a re-laid 2nd-
    conductor bridge stays on its dielectric strip) -- then remove jogs.
    ``clearance`` is the hybrid minimum space, so moved copper keeps the
    thick-film spacing, not the looser Freerouting one. Both put
    everything back if any two nets would join."""
    R = session.freerouting_rules()
    dejog = R.get("remove_jogs", True) if dejog is None else dejog
    shorten = R.get("shorten_tracks", True)
    if not dejog and not shorten:
        return {}
    over = {"keepout_bodies": True}
    if orthogonal is not None:
        over["snap_90"] = bool(orthogonal)
    if clearance:
        over["clearance"] = max(float(clearance), float(R.get("clearance", 0) or 0))
    out = {}
    if shorten:
        try:
            out["shorten"] = session.shorten_tracks(cell_name=cell_name, no_vias=True, **over)
        except Exception as e:
            out["shorten"] = {"error": str(e)}
    if not dejog:
        return out
    try:
        out["dejog"] = session.remove_jogs(cell_name=cell_name, **over)
    except Exception as e:
        out["dejog"] = {"error": str(e)}
        return out
    # remove_jogs may slide a leg onto a track of the same net (it only
    # refuses joining two nets): drop the copy and the doubled-up points
    try:
        out["redundant"] = drop_redundant_tracks(session, cell_name)
    except Exception as e:
        out["redundant"] = {"error": str(e)}
    try:
        out["hairpins"] = remove_hairpins(session, cell_name)
    except Exception as e:
        out["hairpins"] = {"error": str(e)}
    return out


def drop_redundant_tracks(session, cell_name) -> dict:
    """Tidy tracks a clean-up left doubled up: collapse repeated points in
    every track (Path), and delete a track that lies wholly on other copper
    of its own layer (another track, a pad) -- that copper already makes
    the connection, so nothing is lost. One pass; call inside the caller's
    undo step. Returns {"points": n collapsed, "removed": [[(x, y), ...]]}."""
    from shapely.geometry import LineString, Polygon as _SP
    from shapely.ops import unary_union
    from ..core.shapes import Path as _Path
    cell = session.library.get_cell(cell_name)
    collapsed = 0
    for sh in cell.shapes:
        if isinstance(sh, _Path) and len(sh.points) > 2:
            pts = [tuple(sh.points[0])]
            for q in sh.points[1:]:
                if tuple(q) != pts[-1]:
                    pts.append(tuple(q))
            if len(pts) >= 2 and len(pts) != len(sh.points):
                collapsed += len(sh.points) - len(pts)
                sh.points = pts

    def geom(sh):
        try:
            if isinstance(sh, _Path):
                if len(sh.points) < 2:
                    return None
                return LineString(sh.points).buffer(max(sh.width, 1) / 2.0, cap_style=2,
                                                   join_style=2)
            pts = getattr(sh, "points", None)
            return _SP(pts).buffer(0) if pts and len(pts) >= 3 else None
        except Exception:
            return None
    removed = []
    by_layer = {}
    for sh in cell.shapes:
        by_layer.setdefault(sh.layer, []).append(sh)
    for layer, shapes in by_layer.items():
        tracks = [sh for sh in shapes if isinstance(sh, _Path) and len(sh.points) >= 2]
        if len(shapes) < 2 or not tracks:
            continue
        gs = {id(sh): geom(sh) for sh in shapes}
        for t in tracks:
            g = gs.get(id(t))
            if g is None or g.is_empty:
                continue
            others = [gs[id(o)] for o in shapes if o is not t and id(o) in gs
                      and gs[id(o)] is not None and not any(o is r for r in removed)]
            if not others:
                continue
            near = [o for o in others if o.intersects(g)]
            if near and unary_union(near).buffer(1).contains(g):
                removed.append(t)
    for t in removed:
        cell.shapes.remove(t)
    return {"points": collapsed, "removed": [list(t.points) for t in removed]}


def nudge_and_reroute(session, cell_name, st, routed, mapping, passes=None, max_move=None,
                      reroute=None, say=None) -> dict:
    """After a route that left connections open: move unlocked parts out of
    the way (nudge.plan / nudge.apply) and reroute, up to ``passes`` times,
    keeping the best. ``reroute()`` routes the cell afresh and returns (st,
    routed, mapping). A pass that routes no more than the best so far has
    its moves undone and the best routing put back, and the loop stops. No
    part moves more than ``max_move`` um in total; locked parts never move.
    Returns {"moves": {ref: (dx, dy)} kept, "passes", "best": st,
    "log": [text]}."""
    from . import nudge as NG
    say = say or (lambda _m: None)
    S = load_settings(session.library)
    passes = int(S.get("nudge_passes", 3) if passes is None else passes)
    max_move = float(S.get("nudge_max", 500.0) if max_move is None else max_move)
    total, log = {}, []
    best = (st["stats"].get("routed", 0), st, routed, mapping)

    def note(t):
        log.append(t)
        say(t)
    for k in range(passes):
        cur_st, cur_routed = best[1], best[2]
        if not cur_st.get("unrouted"):
            break
        locked = session.locked_parts(cell_name)
        traces = [(t["net"], float(t["widthUm"]), [(q["x"], q["y"]) for q in t["points"]])
                  for t in cur_routed.get("traces") or []]
        pl = NG.plan(cur_routed["design"], cur_routed.get("unrouted") or [], locked=locked,
                     max_move=max_move, traces=traces)
        moves = {}
        for ref, (dx, dy) in pl["moves"].items():
            tx, ty = total.get(ref, (0.0, 0.0))
            # a bond finger ("F_<die>_<pin>") is bounded by the bond rules, not the cap
            if str(ref).startswith("F_") or math.hypot(tx + dx, ty + dy) <= max_move + 1e-6:
                moves[ref] = (dx, dy)
        for w in pl["why"]:
            note("  " + w)
        if not moves:
            note(f"nudge pass {k + 1}: no part can move to help -- stopping")
            break
        note(f"nudge pass {k + 1}: " + ", ".join(
            f"{r} {dx / 1000:+.2f},{dy / 1000:+.2f} mm" for r, (dx, dy) in moves.items()))
        unroute(session, cell_name, keep_locked=True)
        NG.apply(session, cell_name, moves)
        n_st, n_routed, n_map = reroute()
        n = n_st["stats"].get("routed", 0)
        if n > best[0]:
            note(f"nudge pass {k + 1}: {n} routed (was {best[0]}) -- kept")
            for r, (dx, dy) in moves.items():
                tx, ty = total.get(r, (0.0, 0.0))
                total[r] = (tx + dx, ty + dy)
            best = (n, n_st, n_routed, n_map)
        else:
            note(f"nudge pass {k + 1}: {n} routed, no better than {best[0]} -- moves undone, "
                 "best routing put back")
            unroute(session, cell_name, keep_locked=True)
            NG.apply(session, cell_name, {r: (-dx, -dy) for r, (dx, dy) in moves.items()})
            apply_routed(session, best[2], best[3], remove_existing=True)
            d_ = best[2]["design"]
            tidy(session, cell_name, None, d_["routing"]["orthogonal"],
                 d_["rules"]["conductor"]["minSpaceUm"])
            break
    return {"moves": total, "passes": k + 1 if passes else 0, "best": best[1], "log": log}


def hybrid_route(session, cell_name: Optional[str] = None, layers: Optional[int] = None,
                 max_jumpers: Optional[int] = None, jumper_cost: Optional[float] = None,
                 crossover_cost: Optional[float] = None, grid: Optional[int] = None,
                 remove_existing: Optional[bool] = None,
                 timeout: Optional[float] = 600, on_line=None, cancel=None,
                 out_dir: Optional[str] = None, orthogonal: Optional[bool] = None,
                 ripup_passes: Optional[int] = None, exclude_nets=None,
                 shorten: Optional[bool] = None, dejog: Optional[bool] = None,
                 via_optimize: Optional[bool] = None, engine: Optional[str] = None,
                 nudge_passes: Optional[int] = None, nudge_max: Optional[float] = None,
                 crossings: Optional[str] = None,
                 jumper_max: Optional[float] = None,
                 time_budget: Optional[float] = None, net_order=None,
                 jumper_chain: Optional[int] = None) -> dict:
    """Export, route and apply in one go (the apply is one undo step), then
    the clean-ups (crossover optimisation, shorten tracks, remove jogs).
    Anything left None comes from the design: the Autoroute rules
    (layer_mode, keep_existing, ...) and the saved autorouter settings.

    ``crossings`` (one conductor): "jumpers" -- a true one-conductor process,
    every crossing a wire-bond jumper, no printed 2nd-conductor crossover or
    dielectric strip (the Planar engine, or Shape when ``net_order`` or
    ``jumper_chain`` is given; PathFinder can only cross with printed bridges); "printed" -- local printed crossovers
    allowed; None (default) -- "jumpers" when the engine is Auto, else
    "printed".
    ``jumper_max`` (um): longest wire-bond jumper, in place of the default
    (the bond rules' max length, capped at 3 mm); never past the bond rules'
    max length. ``time_budget`` (s): the Shape engine's rip-up time
    (default 180 s). ``net_order``: nets the Shape engine routes first, in
    this order (the rest after them, easiest first). ``jumper_chain``: how
    many wire-bond jumpers one connection may chain (default 3 with
    crossings="jumpers", else 1)."""
    H = load_settings(session.library)
    R = session.freerouting_rules()
    layers = layers_for(session, R) if layers is None else int(layers)
    max_jumpers = H["max_jumpers"] if max_jumpers is None else max_jumpers
    asked_cost = jumper_cost             # None: the planar router's own price
    jumper_cost = H["jumper_cost"] if jumper_cost is None else jumper_cost
    crossover_cost = H["crossover_cost"] if crossover_cost is None else crossover_cost
    grid = H["grid"] if grid is None else grid
    ripup_passes = H["ripup_passes"] if ripup_passes is None else ripup_passes
    if remove_existing is None:
        remove_existing = not bool(R.get("keep_existing", True))
    engine = (H.get("engine") or "pathfinder") if engine is None else str(engine).lower()
    if crossings is None:
        crossings = H.get("crossings") or ("jumpers" if engine == "auto" else "printed")
    crossings = str(crossings).lower()
    jumpers_only = int(layers) < 2 and crossings.startswith("jump")
    if jumpers_only and engine in ("auto", "pathfinder"):
        # a net order and a jumper chain are the Shape engine's own options
        engine = "shape" if net_order or jumper_chain is not None else "planar"
        if on_line:
            on_line("one conductor, wire-bond jumpers only: "
                    + ("Planar engine" if engine == "planar" else
                       "Shape engine (net order / jumper chain asked for)"))
    elif int(layers) < 2 and engine == "auto":
        engine = "shape"                 # printed crossovers wanted: Planar lays none
    design, mapping = export_design(session, cell_name, layers=layers, max_jumpers=max_jumpers,
                                    jumper_cost=jumper_cost, crossover_cost=crossover_cost,
                                    grid=grid, orthogonal=orthogonal, ripup_passes=ripup_passes,
                                    exclude_nets=exclude_nets,
                                    keep_existing=not remove_existing)
    if jumper_max:
        jr = design["rules"]["jumper"]
        jr["maxLengthUm"] = int(min(float(jumper_max), design["rules"]["bondWire"]["maxLengthUm"]))
    chain = jumper_chain if jumper_chain is not None else (3 if jumpers_only else 1)
    design["routing"]["jumperChain"] = max(1, int(chain))
    if jumpers_only:
        # no printed crossovers: no local dielectric, no 2nd-conductor bridges
        mapping["local_diel"] = -1
        mapping["local_keepouts"] = None
    if engine == "auto":
        engine, why = choose_engine(session, design, mapping, layers)
        if on_line:
            on_line(f"Auto engine: {engine} -- {why}")
    if engine == "freerouting":
        # Freerouting proper (Specctra round trip) on a full dielectric sheet
        name = mapping["cell"]
        fr = session.freeroute(cell_name=name, timeout=timeout, on_line=on_line, cancel=cancel,
                               layer_mode="two", remove_existing=bool(remove_existing),
                               keep_existing=not remove_existing)
        un = list(fr.get("unrouted") or [])
        return {"engine": "freerouting", "layers": 2, "cell": name, "freerouting": fr,
                "traces": fr.get("wires", 0), "windows": fr.get("vias", 0), "crossovers": 0,
                "jumpers": 0, "bonds": 0, "removed_tracks": 0,
                "stats": {"connections": fr.get("nets", 0), "routed": fr.get("complete", 0),
                          "engine": "freerouting", "unit": "nets"},
                "unrouted": [{"net": n} for n in un], "issues": [], "kept": {}}
    if engine == "pathfinder":
        # negotiated congestion (every net every round) -- completion first
        from . import pathfinder as _pf
        routed = pf_route(design, mapping, on_line=on_line, cancel=cancel)
        code, tail, paths = 0, [], {}
    elif engine == "planar":
        # one conductor: negotiated congestion with wire-bond jumpers in the cost
        routed = planar_route(design, mapping, max_jumpers=max_jumpers, jumper_max=jumper_max,
                              jumper_cost=asked_cost, time_budget=time_budget, on_line=on_line, cancel=cancel)
        code, tail, paths = 0, [], {}
    elif engine == "shape":
        # native Python gridless shape router (planar + printed-jumper crossovers)
        from . import shape_router as _shape
        if on_line:
            on_line("shape router: gridless planar + local-dielectric crossovers")
        routed = _shape.route(design, max_jumpers=max_jumpers,
                              allow_crossovers=not jumpers_only,
                              local_dielectric=mapping.get("local_diel", -1) >= 0,
                              cond2_keepouts=mapping.get("local_keepouts"),
                              on_line=on_line, cancel=cancel,
                              passes=1 + max(0, int(ripup_passes)),
                              time_budget=180.0 if time_budget is None else float(time_budget),
                              order=list(net_order) if net_order else None)
        code, tail, paths = 0, [], {}
    else:
        code, routed, tail, paths = run_router(design, out_dir=out_dir, timeout=timeout,
                                               on_line=on_line, cancel=cancel)
        if routed is None:
            raise LayoutError("the hybrid router wrote no result (exit code "
                              f"{code}):\n" + "\n".join(tail[-12:]))
    st = apply_routed(session, routed, mapping, remove_existing=remove_existing)
    st.update(exit_code=code, paths=paths, log=tail[-12:], layers=int(layers), engine=engine,
              unbonded=mapping.get("unbonded") or [],
              orthogonal=design["routing"]["orthogonal"])
    # the Java via/track clean-ups don't understand the local crossovers, so
    # the gridless/PathFinder engines get the jog removal only
    if engine == "planar":
        st["cleanup"] = {}               # its own polish has done it, jumpers included
    elif engine in ("shape", "pathfinder"):
        st["cleanup"] = tidy(session, mapping["cell"], dejog, design["routing"]["orthogonal"],
                             design["rules"]["conductor"]["minSpaceUm"])
    else:
        st["cleanup"] = finish(session, mapping["cell"], shorten, dejog,
                               design["routing"]["orthogonal"], via_optimize, layers)
    st["kept"] = mapping.get("kept") or {}

    def needless(result):
        # a crossover the finished routing no longer needs: re-route its net
        # without one (local crossovers only; full dielectric = vias)
        if engine == "pathfinder" and int(layers) >= 2 and \
                H.get("drop_needless_crossovers", True) and \
                not mapping.get("full_dielectric"):
            from .xover_cleanup import remove_needless_crossovers
            try:
                result["needless_crossovers"] = remove_needless_crossovers(
                    session, mapping["cell"], on_line=on_line)
            except Exception as e:
                result["needless_crossovers"] = {"error": str(e)}
        return result
    # move unlocked parts to finish what PathFinder left open (best kept)
    np_ = int(H.get("nudge_passes", 3) if nudge_passes is None else nudge_passes)
    if engine == "pathfinder" and np_ > 0 and st.get("unrouted"):
        def again():
            return _route_fresh(session, mapping["cell"], layers, dejog, on_line, cancel)
        res = nudge_and_reroute(session, mapping["cell"], st, routed, mapping, passes=np_,
                                max_move=nudge_max, reroute=again, say=on_line)
        best = res["best"]
        best["nudge"] = {"moves": res["moves"], "log": res["log"]}
        best["kept"] = st["kept"]
        return needless(best)
    return needless(st)


#: Auto engine: SLI crossings per connection from which a board without
#: printed resistors is routed on a full dielectric sheet by Freerouting
DENSE_CROSSINGS = 0.3


def sli_crossings(design) -> tuple:
    """(crossings, connections) of the exported design's straight-line
    interconnects: each net's pads joined by a shortest spanning tree, and
    how often two nets' lines cross."""
    from ..core.autoplace import seg_crossings
    pts = {}
    for p in design.get("substratePads") or []:
        n = p.get("net") or ""
        if n and not n.startswith("~"):
            q = p["position"]
            pts.setdefault(n, []).append((float(q["x"]), float(q["y"])))
    for c in design.get("components") or []:
        for key in ("pinA", "pinB"):
            pin = c.get(key) or {}
            n = pin.get("net") or ""
            q = pin.get("position") or c.get("position")
            if n and not n.startswith("~") and q:
                pts.setdefault(n, []).append((float(q["x"]), float(q["y"])))
    segs, conns = {}, 0
    for n, ps in pts.items():
        if len(ps) < 2:
            continue
        conns += len(ps) - 1
        inside, rest, out = [ps[0]], ps[1:], []
        while rest:                                   # Prim's spanning tree
            a, b = min(((a, b) for a in inside for b in rest),
                       key=lambda e: (e[0][0] - e[1][0]) ** 2 + (e[0][1] - e[1][1]) ** 2)
            out.append((a, b))
            inside.append(b)
            rest.remove(b)
        segs[n] = out
    names = sorted(segs)
    x = sum(seg_crossings(segs[a], segs[b]) for i, a in enumerate(names) for b in names[i + 1:])
    return x, conns


def choose_engine(session, design, mapping, layers: int) -> tuple:
    """The engine for this board (Autoroute's Auto): (engine, why).

    * one conductor -- Planar (negotiated, wire-bond jumpers the crossings);
    * pads or bond fingers on the 2nd conductor, or Full dielectric ticked
      -- a full dielectric sheet: Freerouting (gridless, push-and-shove),
      else PathFinder in its full-dielectric mode if Freerouting is not
      installed;
    * printed resistors -- PathFinder: local crossovers keep the
      dielectric off the ink, which a full sheet can't;
    * otherwise by density: DENSE_CROSSINGS or more straight-line
      crossings per connection -- Freerouting; fewer -- PathFinder."""
    from ..io import app_settings
    from ..io.specctra import find_freerouting
    if int(layers) < 2:
        return "planar", "one conductor: wire-bond jumpers are the crossings"
    fr = find_freerouting(app_settings.get_setting(app_settings.FREEROUTING_PATH_KEY))
    n2 = sum(1 for p in design.get("substratePads") or []
             if p.get("layer") == "COND2" and not str(p.get("net") or "").startswith("~"))
    if n2 or mapping.get("full_dielectric"):
        why = (f"{n2} pad(s) / bond finger(s) on the 2nd conductor" if n2
               else "Full dielectric ticked") + ": a full dielectric sheet"
        if fr:
            return "freerouting", why
        mapping["full_dielectric"] = True
        return "pathfinder", why + " (Freerouting not installed: PathFinder, full dielectric)"
    res = sum(1 for c in design.get("components") or []
              if str(c.get("kind", "")).upper() == "PRINTED_RESISTOR")
    if res:
        return "pathfinder", (f"{res} printed resistor(s): local crossovers keep the "
                              "dielectric off the ink")
    x, conns = sli_crossings(design)
    dens = x / conns if conns else 0.0
    if dens >= DENSE_CROSSINGS and fr:
        return "freerouting", (f"{x} straight-line crossing(s) over {conns} connection(s) "
                               f"({dens:.2f} each): dense, a full dielectric sheet")
    return "pathfinder", (f"{x} straight-line crossing(s) over {conns} connection(s) "
                          f"({dens:.2f} each): a few local crossovers")


def planar_route(design, mapping, max_jumpers: int = 0, jumper_max=None, jumper_cost=None,
                 time_budget=None, on_line=None, cancel=None) -> dict:
    """The planar router (one conductor, negotiated, wire-bond jumpers: see
    hlayout.scripting.planar_router) on an exported design. ``jumper_cost``:
    mm of track a jumper is worth (None: the router's own, 8)."""
    from . import planar_router
    ox, oy = mapping["origin"]
    nofly = [(r, (b[0] - ox, b[1] - oy, b[2] - ox, b[3] - oy)) for r, b in mapping.get("nofly") or []]
    if len((design.get("routing") or {}).get("routingLayers") or []) > 1 and on_line:
        on_line("planar router: 1st conductor only -- crossings are wire-bond jumpers")
    return planar_router.route(design, nofly, max_jumpers=int(max_jumpers or 0),
                               jumper_max=jumper_max, time_budget=time_budget,
                               on_line=on_line, cancel=cancel,
                               **({} if jumper_cost is None else
                                  {"jumper_cost": 1000.0 * float(jumper_cost)}))


def pf_route(design, mapping, on_line=None, cancel=None) -> dict:
    """PathFinder on an exported design, in the mode the mapping says:
    local crossover strips, or (full_dielectric) the 2nd conductor as a full
    routing layer with vias -- its keep-outs then the design's own (the band
    outside the dielectric sheet and its holes), not the local ones."""
    from . import pathfinder as _pf
    full = bool(mapping.get("full_dielectric"))
    n2 = sum(1 for p in design.get("substratePads") or [] if p.get("layer") == "COND2")
    if n2 and not full and on_line:
        on_line(f"WARNING: {n2} pad(s) / bond finger(s) are on the 2nd conductor; without "
                "Full dielectric PathFinder reaches them on the 1st -- tick Full dielectric "
                "(Router tab), or fan the dies out onto the 1st conductor")
    return _pf.route(design, local_dielectric=full or mapping.get("local_diel", -1) >= 0,
                     cond2_keepouts=None if full else mapping.get("local_keepouts"),
                     full_dielectric=full, on_line=on_line, cancel=cancel)


def _route_fresh(session, cell_name, layers, dejog, on_line, cancel):
    """One PathFinder route of the cell from scratch (for the nudge loop):
    (st, routed, mapping)."""
    from . import pathfinder as _pf
    design, mapping = export_design(session, cell_name, layers=layers, keep_existing=False)
    routed = pf_route(design, mapping, on_line=on_line, cancel=cancel)
    st = apply_routed(session, routed, mapping, remove_existing=True)
    st.update(exit_code=0, paths={}, log=[], layers=int(layers), engine="pathfinder",
              unbonded=mapping.get("unbonded") or [], orthogonal=design["routing"]["orthogonal"])
    st["cleanup"] = tidy(session, mapping["cell"], dejog, design["routing"]["orthogonal"],
                         design["rules"]["conductor"]["minSpaceUm"])
    return st, routed, mapping


def remove_hairpins(session, cell_name) -> dict:
    """Collapse hairpins a clean-up left: a track that runs one way, jogs
    sideways by no more than its width (so the two legs' copper touches),
    and runs straight back -- a U squeezed shut, the loop going nowhere.
    The overlap is cut out and the legs joined where they stop
    overlapping; the new jog lies inside the copper already there, so no
    clearance changes. Tracks of one layer and width meeting end to end
    (nothing else at the joint) are first joined so a U split over two
    tracks is seen too. Call inside the caller's undo step. Returns
    {"hairpins": n, "joined": n}."""
    from shapely.geometry import Point as _Pt, Polygon as _SP
    from ..core.shapes import Path as _Path
    cell = session.library.get_cell(cell_name)

    def clean(pts):
        out = []
        for q in pts:
            q = (int(round(q[0])), int(round(q[1])))
            if out and q == out[-1]:
                continue
            if len(out) >= 2:
                (ax, ay), (bx, by) = out[-2], out[-1]
                if (ax == bx == q[0]) or (ay == by == q[1]):
                    # collinear: keep going straight (a reversal is kept
                    # here -- it is what the hairpin pass looks for)
                    if (bx - ax) * (q[0] - bx) + (by - ay) * (q[1] - by) > 0:
                        out[-1] = q
                        continue
            out.append(q)
        return out

    # 1. join tracks meeting end to end with nothing else at the joint
    joined = 0
    others = [sh for sh in cell.shapes if not isinstance(sh, _Path)]
    changed = True
    while changed:
        changed = False
        paths = [sh for sh in cell.shapes if isinstance(sh, _Path) and len(sh.points) >= 2]
        ends = {}
        for p in paths:
            for k in (0, -1):
                ends.setdefault((p.layer, tuple(p.points[k])), []).append((p, k))
        for (layer, pt), lst in ends.items():
            if len(lst) != 2:
                continue
            (a, ka), (b, kb) = lst
            if a is b or a.width != b.width or getattr(a, "datatype", 0) != getattr(b, "datatype", 0):
                continue
            hit = _Pt(pt).buffer(1)
            if any(o.layer == layer and len(getattr(o, "points", []) or []) >= 3
                   and _SP(o.points).buffer(0).intersects(hit) for o in others):
                continue              # a pad / via there: keep the joint
            pa = list(a.points) if ka == -1 else list(a.points)[::-1]
            pb = list(b.points) if kb == 0 else list(b.points)[::-1]
            a.points = clean(pa + pb[1:])
            cell.shapes.remove(b)
            joined += 1
            changed = True
            break

    # 2. squeeze out hairpins -- only where nothing else (a pad, a via,
    # another track, a part) touches the copper that is cut away
    from shapely.geometry import LineString as _LS
    from .autoplace_session import _xf

    def body(pts, wd):
        return _LS(pts).buffer(wd / 2.0, cap_style=2, join_style=2) if len(pts) >= 2 else None

    def boxes():
        out = []
        for r in cell.srefs:
            try:
                bb = session.library.cell_bbox(r.cell_name)
            except Exception:
                bb = None
            if bb:
                f = _xf(r)
                xs, ys = zip(*(f(q) for q in ((bb[0], bb[1]), (bb[2], bb[1]),
                                               (bb[2], bb[3]), (bb[0], bb[3]))))
                out.append(_SP([(min(xs), min(ys)), (max(xs), min(ys)),
                                (max(xs), max(ys)), (min(xs), max(ys))]))
        return out
    part_boxes = boxes()

    def touched(p, cut):
        if cut is None or cut.is_empty:
            return False
        for o in cell.shapes:
            if o is p or o.layer != p.layer:
                continue
            g = body(o.points, o.width) if isinstance(o, _Path) else (
                _SP(o.points).buffer(0) if len(getattr(o, "points", []) or []) >= 3 else None)
            if g is not None and g.intersects(cut):
                return True
        return any(b.intersects(cut) for b in part_boxes)

    n = 0
    for p in [sh for sh in cell.shapes if isinstance(sh, _Path)]:
        w = max(int(p.width), 1)
        again = True
        while again:
            again = False
            pts = clean(p.points)
            for i in range(1, len(pts) - 2):
                a, b, c, d = pts[i - 1], pts[i], pts[i + 1], pts[i + 2]
                jog = abs(c[0] - b[0]) + abs(c[1] - b[1])
                if not (0 < jog <= w):
                    continue
                if a[0] == b[0] and c[0] == d[0] and b[1] == c[1]:       # vertical legs
                    s1, s3 = b[1] - a[1], d[1] - c[1]
                    if s1 * s3 >= 0:
                        continue                                       # not a U
                    back = min(abs(s1), abs(s3))
                    if back <= w:
                        continue
                    if abs(s3) >= abs(s1):
                        mid = (c[0], a[1])
                    else:
                        mid = (b[0], d[1])
                elif a[1] == b[1] and c[1] == d[1] and b[0] == c[0]:     # horizontal legs
                    s1, s3 = b[0] - a[0], d[0] - c[0]
                    if s1 * s3 >= 0:
                        continue
                    back = min(abs(s1), abs(s3))
                    if back <= w:
                        continue
                    if abs(s3) >= abs(s1):
                        mid = (a[0], c[1])
                    else:
                        mid = (d[0], b[1])
                else:
                    continue
                newp = clean(pts[:i] + [mid] + pts[i + 2:])
                cut = body(pts, w).difference(body(newp, w)).buffer(-1)
                if touched(p, cut):
                    continue
                p.points = newp
                n += 1
                again = True
                break
    return {"hairpins": n, "joined": joined}

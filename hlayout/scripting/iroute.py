# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interactive route (IROUTE): route one SLI at a time.

The user picks an SLI (a straight-line interconnect: one ratsnest edge
between two copper groups of a net that aren't joined yet); this routes
just that connection and hands back a plan -- what would be drawn, in
world coordinates, with its length, vias, crossovers and jumpers -- that
commit() then draws as one undo step. Spec: "HLayout Interactive Router
-- Spec and Plan" (Phase 1: engine).

Engines (all through hybridroute.export_design(keep_existing=True), so
every track, via and jumper already drawn stays and is walked around):

  * ``2layer``  -- PathFinder with COND2 a full routing layer under one
    dielectric sheet, layers joined by the design's via;
  * ``xover``   -- PathFinder on COND1, crossing with local COND2
    crossovers on their own dielectric strips (kept off resistor ink);
  * ``jumper``  -- the shape router on COND1, crossing with wire-bond
    jumpers only;
  * ``auto``    -- the process's own choice (Autoroute's layer mode and
    Full dielectric setting); on one conductor, a jumper when no
    crossover fits.

Only the picked connection is routed: the design carries
``routing.only = {net, a, b}`` and ShapeProblem keeps just the two copper
groups of that net nearest the SLI's ends (shape_router._only_groups).

Collision modes (``collide``): ``walk`` -- other nets' copper is hard;
``shove`` (default) -- when walking round fails, other nets' interactive
routes are pushed aside: the pick is routed as if they weren't there, the
routes that path runs into are taken out, the pick is drawn, and each
pushed route is routed again between its own ends (itself pushing, up to
SHOVE_DEPTH deep and SHOVE_MAX_ITEMS routes in all). Every try runs in a
sandbox that is put back afterwards; a plan that shoves carries the
steps, and commit() replays them as one undo step. Only interactive
routes are pushed: pads, parts, dies, resistors, Autoroute's and
hand-drawn copper stay where they are.

``nudge`` (the default) goes one step further when shoving fails too:
unlocked parts are moved a little (Autoroute's nudge planner, nudge.plan:
at most the Nudge tab's max move, never opening a channel between two
connected parts, copper spacing kept to other parts). A part only moves if
every track on it is an interactive route (those are taken out and routed
again after the move); a die takes its bonds and fingers with it. The
moved part must also keep the spacing to every other net's fixed copper.

What commit() draws is LOCKED: its shape signatures go in tech_params
under LOCK_KEY (per cell), and Autoroute (apply_routed / export_design)
and Unroute leave locked shapes alone. release() unlocks them. Each
committed route is also recorded under ROUTES_KEY (its net, its SLI's
ends, its shapes) so push and shove can take it out and route it again.
"""
import hashlib
import json
import math
import time
from contextlib import contextmanager
from typing import Optional

from ..core.errors import LayoutError

MODES = ("auto", "2layer", "xover", "jumper")
_ALIASES = {"2L": "2layer", "TWO": "2layer", "2LAYER": "2layer", "XOVER": "xover",
            "CROSSOVER": "xover", "JUMPER": "jumper", "AUTO": "auto"}
#: tech_params: {cell: [[layer, x0, y0, x1, y1], ...]} -- interactive routes, locked
LOCK_KEY = "iroute_locked"
#: tech_params: {cell: {route id: {"net", "a", "b", "mode", "sigs"}}} -- committed routes
ROUTES_KEY = "iroute_routes"
COLLIDE = ("nudge", "shove", "walk")
#: push and shove limits (spec): chain depth, routes moved per pick, seconds per pick
SHOVE_DEPTH = 8
SHOVE_MAX_ITEMS = 50
SHOVE_SECONDS = 5.0
#: a pick's whole budget, seconds: shove gets up to SHOVE_SECONDS of it,
#: part moves (nudge) what is left
PICK_SECONDS = 10.0
#: node expansions per search in a jumper attempt (shape router; its own default 40000)
JUMPER_EXPAND_CAP = 6000
#: seconds a jumper attempt keeps trying landing pairs before it gives up
JUMPER_SECONDS = 0.8


def norm_mode(mode) -> str:
    m = str(mode or "auto").strip()
    m = _ALIASES.get(m.upper(), m.lower())
    if m not in MODES:
        raise LayoutError(f"interactive route mode must be one of {', '.join(MODES)}, not {mode!r}")
    return m


# --- locks ------------------------------------------------------------------------

def locked_sigs(library, cell_name) -> set:
    """Signatures (layer, x0, y0, x1, y1) of the locked interactive-route
    shapes in ``cell_name``."""
    try:
        d = json.loads(library.tech_params.get(LOCK_KEY) or "{}")
    except (ValueError, TypeError):
        return set()
    return {tuple(int(v) for v in s) for s in (d.get(cell_name) or [])}


def _save_locked(library, cell_name, sigs) -> None:
    try:
        d = json.loads(library.tech_params.get(LOCK_KEY) or "{}")
    except (ValueError, TypeError):
        d = {}
    if sigs:
        d[cell_name] = sorted([list(s) for s in sigs])
    else:
        d.pop(cell_name, None)
    library.tech_params[LOCK_KEY] = json.dumps(d)


def _sig(sh):
    return (int(sh.layer), *(int(round(v)) for v in sh.bbox()))


def live_locked(session, cell_name) -> set:
    """The locked signatures that still match a shape in the cell (a shape
    moved or deleted by hand drops out of the lock)."""
    cell = session.library.get_cell(cell_name)
    have = {_sig(sh) for sh in cell.shapes}
    return locked_sigs(session.library, cell_name) & have


def release(session, cell_name: Optional[str] = None) -> int:
    """Unlock every interactive route in the cell (one undo step), so
    Autoroute and Unroute treat them like any other routing (and push and
    shove no longer moves them). Returns how many shapes were unlocked."""
    name = cell_name or session.current_cell_name
    n = len(locked_sigs(session.library, name))
    with session._batch():
        _save_locked(session.library, name, set())
        _save_routes(session.library, name, {})
    session._notify()
    return n


# --- committed routes (what push and shove may move) ------------------------------

def _load_routes(library, cell_name) -> dict:
    try:
        d = json.loads(library.tech_params.get(ROUTES_KEY) or "{}")
    except (ValueError, TypeError):
        return {}
    return dict(d.get(cell_name) or {})


def _save_routes(library, cell_name, routes) -> None:
    try:
        d = json.loads(library.tech_params.get(ROUTES_KEY) or "{}")
    except (ValueError, TypeError):
        d = {}
    if routes:
        d[cell_name] = routes
    else:
        d.pop(cell_name, None)
    library.tech_params[ROUTES_KEY] = json.dumps(d)


def _rid(sigs) -> str:
    """A route's id: from its shapes, so a replayed commit gets the same one."""
    return hashlib.sha1(json.dumps(sorted(list(s) for s in sigs)).encode()).hexdigest()[:12]


def live_routes(session, cell_name) -> dict:
    """{route id: {"net", "a", "b", "mode", "sigs" (set)}} -- the committed
    interactive routes whose shapes are all still in the cell (one moved
    or deleted by hand is no longer a route push and shove can move)."""
    cell = session.library.get_cell(cell_name)
    have = {_sig(sh) for sh in cell.shapes}
    out = {}
    for rid, r in _load_routes(session.library, cell_name).items():
        sigs = {tuple(int(v) for v in x) for x in r.get("sigs") or []}
        if sigs and sigs <= have:
            out[rid] = dict(r, sigs=sigs)
    return out


def _remove_route(session, name, rid) -> int:
    """Take a committed route's shapes out (no undo step: the caller's)."""
    routes = _load_routes(session.library, name)
    r = routes.pop(rid, None)
    if r is None:
        return 0
    sigs = {tuple(int(v) for v in x) for x in r.get("sigs") or []}
    cell = session.library.get_cell(name)
    keep = [sh for sh in cell.shapes if _sig(sh) not in sigs]
    n = len(cell.shapes) - len(keep)
    cell.shapes[:] = keep
    _save_routes(session.library, name, routes)
    _save_locked(session.library, name, locked_sigs(session.library, name) - sigs)
    return n


@contextmanager
def _sandbox(session, name):
    """Try edits on the live design and put it back afterwards: the cell's
    shapes and the technology params are restored, no undo step is made
    and no change is announced."""
    import copy
    lib = session.library
    cell = lib.get_cell(name)
    # a full copy: moving a part (nudge) changes its instance and the bond
    # and finger shapes that go with it in place, not just the lists
    keep = copy.deepcopy({"shapes": cell.shapes, "srefs": cell.srefs,
                          "arefs": getattr(cell, "arefs", [])})
    shapes, srefs, arefs = list(cell.shapes), list(cell.srefs), list(getattr(cell, "arefs", []))
    cells = set(lib.cells)
    params = dict(lib.tech_params)
    prev = session._suspend_checkpoint
    cbs = list(getattr(session, "_on_change", []))
    session._suspend_checkpoint = True
    session._on_change = []
    try:
        yield
    finally:
        # put the original objects back (whatever holds them -- the canvas's
        # selection -- still sees the design), each restored to its old state
        for objs, saved in ((shapes, keep["shapes"]), (srefs, keep["srefs"]), (arefs, keep["arefs"])):
            for o, c in zip(objs, saved):
                o.__dict__.update(copy.deepcopy(c.__dict__)) if hasattr(o, "__dict__") else None
        cell.shapes[:] = shapes
        cell.srefs[:] = srefs
        if hasattr(cell, "arefs"):
            cell.arefs[:] = arefs
        for extra in set(lib.cells) - cells:
            lib.cells.pop(extra, None)
        lib.tech_params.clear()
        lib.tech_params.update(params)
        session._suspend_checkpoint = prev
        session._on_change = cbs


# --- picking an SLI ---------------------------------------------------------------

def _pt_seg(px, py, ax, ay, bx, by) -> float:
    ux, uy = bx - ax, by - ay
    L2 = ux * ux + uy * uy
    if L2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * ux + (py - ay) * uy) / L2))
    return math.hypot(px - (ax + t * ux), py - (ay + t * uy))


def slis(session, cell_name: Optional[str] = None, net: Optional[str] = None) -> list:
    """Every unrouted SLI: [{"net", "a": (x, y), "b": (x, y), "length"}]
    (world DBU), shortest first."""
    data = session.sli(cell_name=cell_name, nets=[net] if net else None)
    out = []
    for n in data.get("nets") or []:
        nm = str(n.get("net") or "")
        if not nm or nm.startswith("~") or nm.lower().startswith("unconnected"):
            continue                      # no-connect nets: nothing to route (as Autoroute)
        for seg in n.get("segments") or []:
            x0, y0, x1, y1 = (float(v) for v in seg)
            out.append({"net": n["net"], "a": (x0, y0), "b": (x1, y1),
                        "length": math.hypot(x1 - x0, y1 - y0)})
    out.sort(key=lambda s: (s["length"], s["net"]))
    return out


def pick_sli(session, cell_name=None, at=None, sli=None, net=None) -> dict:
    """The SLI to route: the one nearest the point ``at``, the one whose
    ends match ``sli`` = (x0, y0, x1, y1), or the shortest one of ``net``."""
    cand = slis(session, cell_name, net=net if (net and at is None and sli is None) else None)
    if net:
        cand = [s for s in cand if s["net"] == net] or cand
    if not cand:
        raise LayoutError(f"no unrouted SLI{' on net ' + net if net else ''} -- nothing to route")
    if sli is not None:
        x0, y0, x1, y1 = (float(v) for v in sli)

        def d(s):
            f = math.hypot(s["a"][0] - x0, s["a"][1] - y0) + math.hypot(s["b"][0] - x1, s["b"][1] - y1)
            r = math.hypot(s["a"][0] - x1, s["a"][1] - y1) + math.hypot(s["b"][0] - x0, s["b"][1] - y0)
            return min(f, r)
        return min(cand, key=d)
    if at is not None:
        px, py = float(at[0]), float(at[1])
        return min(cand, key=lambda s: _pt_seg(px, py, *s["a"], *s["b"]))
    return cand[0]


# --- planning ---------------------------------------------------------------------

def _run_engine(session, design, mapping, mode, on_line, cancel, time_budget):
    from . import pathfinder as _pf
    from . import shape_router as _shape
    if mode == "jumper":
        # a failed jumper search can run for many seconds: cap each search's
        # node expansions so an interactive pick answers in a second or two
        cap0, dl0 = _shape._EXPAND_CAP, _shape._DEADLINE
        _shape._EXPAND_CAP = JUMPER_EXPAND_CAP
        _shape._DEADLINE = time.time() + JUMPER_SECONDS
        try:
            return "shape", _shape.route(design, local_dielectric=False, allow_crossovers=False,
                                         on_line=on_line, cancel=cancel, passes=1,
                                         time_budget=time_budget)
        finally:
            _shape._EXPAND_CAP, _shape._DEADLINE = cap0, dl0
    full = bool(mapping.get("full_dielectric"))
    return "pathfinder", _pf.route(design, local_dielectric=full or mapping.get("local_diel", -1) >= 0,
                                   cond2_keepouts=None if full else mapping.get("local_keepouts"),
                                   full_dielectric=full, on_line=on_line, cancel=cancel,
                                   time_budget=time_budget, rescue=False)


def _preview(routed, mapping) -> list:
    """What commit() would draw, world DBU: [{"kind", "layer", "points" |
    "at", "width"}] -- tracks, vias, crossovers (COND2 bridge), jumper lands
    and jumper bonds."""
    ox, oy = mapping["origin"]
    L = dict(mapping["layers"])
    W = lambda q: (round(float(q["x"]) + ox), round(float(q["y"]) + oy))
    out = []
    for t in routed.get("traces") or []:
        out.append({"kind": "track", "layer": L.get(t.get("layer"), L["COND1"]),
                    "points": [W(q) for q in t.get("points") or []],
                    "width": int(t.get("widthUm") or 0)})
    for w in routed.get("windows") or []:
        out.append({"kind": "via", "layer": L["COND1"], "at": W(w["position"]),
                    "width": int(w.get("padUm") or 0)})
    for c in routed.get("crossovers") or []:
        out.append({"kind": "crossover", "layer": L["COND2"],
                    "points": [W(q) for q in c.get("bridge") or []],
                    "width": int(c.get("widthUm") or 0),
                    "diel_width": int(c.get("dielWidthUm") or 0)})
    known = set(mapping.get("pads") or [])
    for p in (routed.get("design") or {}).get("substratePads") or []:
        if p.get("id") in known:
            continue
        out.append({"kind": "land", "layer": L.get(p.get("layer"), L["COND1"]),
                    "at": W(p["position"]), "width": int(p.get("widthUm") or 0)})
    pads = {p["id"]: p for p in (routed.get("design") or {}).get("substratePads") or []}
    knownw = set(mapping.get("wires") or [])
    for w in (routed.get("design") or {}).get("wires") or []:
        f, t = w.get("from") or {}, w.get("to") or {}
        if w.get("id") in knownw or f.get("kind") != "SUBSTRATE_PAD" or t.get("kind") != "SUBSTRATE_PAD":
            continue
        pa, pb = pads.get(f.get("pad")), pads.get(t.get("pad"))
        if pa and pb:
            out.append({"kind": "jumper", "layer": mapping["bond_layer"],
                        "points": [W(pa["position"]), W(pb["position"])],
                        "width": int(mapping.get("bond_width") or 30)})
    return out


def _jumper_over_part(preview, mapping):
    """The ref of a part (or die) a jumper in ``preview`` flies over, or
    None -- apply_routed() refuses such a jumper, so a plan must too."""
    from .hybridroute import _seg_hits_box
    boxes = [(ref, tuple(b)) for ref, b in (mapping.get("nofly") or [])]
    for p in preview:
        if p["kind"] == "jumper":
            a, b = p["points"][0], p["points"][-1]
            for ref, box in boxes:
                if _seg_hits_box(a, b, box):
                    return ref
    return None


def _summary(preview) -> dict:
    length = 0.0
    bends = 0
    for p in preview:
        if p["kind"] in ("track", "crossover"):
            pts = p["points"]
            length += sum(math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
                          for i in range(1, len(pts)))
            bends += max(0, len(pts) - 2)
    return {"length_um": round(length), "bends": bends,
            "vias": sum(p["kind"] == "via" for p in preview),
            "crossovers": sum(p["kind"] == "crossover" for p in preview),
            "jumpers": sum(p["kind"] == "jumper" for p in preview)}


def cost(summary, costs=None) -> float:
    """The route's cost (spec): length mm + 0.5 per bend + 5 per via +
    crossover cost per crossover + jumper cost per jumper."""
    c = {"bend": 0.5, "via": 5.0, "crossover": 10.0, "jumper": 50.0}
    c.update(costs or {})
    return round(summary["length_um"] / 1000.0 + c["bend"] * summary["bends"]
                 + c["via"] * summary["vias"] + c["crossover"] * summary["crossovers"]
                 + c["jumper"] * summary["jumpers"], 3)


def plan(session, at=None, sli=None, net: Optional[str] = None, mode: str = "auto",
         cell_name: Optional[str] = None, on_line=None, cancel=None,
         time_budget: float = 20.0, collide: str = "nudge", width: Optional[float] = None,
         avoid=None, waypoints=None) -> dict:
    """Route one SLI without changing the design. Pick it by a point
    ``at`` (the SLI nearest), by its ends ``sli`` = (x0, y0, x1, y1), or
    the shortest of ``net``. ``collide``: nudge (default: push other nets'
    interactive routes aside when walking round fails, and move unlocked
    parts when that fails too), shove (routes only) or walk.
    Returns {"ok", "net", "a", "b", "mode", "engine", "preview",
    "summary", "cost", "reason", "time_s", "pushed"} plus what commit()
    needs (the router's result and mapping, or the shove's steps).
    ``width`` (DBU): the track width for this route (default: the net's).
    ``avoid``: earlier plans' previews whose corridors this one keeps off
    (an alternative route, Tab). ``waypoints``: [(x, y), ...] the route must
    pass through, in order (routed leg by leg, walking round)."""
    t0 = time.time()
    mode = norm_mode(mode)
    collide = str(collide or "shove").lower()
    if collide not in COLLIDE:
        raise LayoutError(f"collide must be one of {', '.join(COLLIDE)}, not {collide!r}")
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell; call new_cell()/use_cell() first")
    s = pick_sli(session, name, at=at, sli=sli, net=net)
    if waypoints:
        p = _route_waypoints(session, name, s, mode, [tuple(map(float, w)) for w in waypoints],
                             on_line, cancel, time_budget, width)
        p["time_s"] = round(time.time() - t0, 3)
        return p
    p = _route_sli(session, name, s, mode, on_line, cancel, time_budget, width=width,
                   avoid=avoid)
    p["pushed"] = []
    p["moved"] = {}
    if not p["ok"] and collide in ("shove", "nudge") and not p.get("joined") \
            and not p.get("header"):
        state = {"moved": 0, "deadline": t0 + SHOVE_SECONDS}
        sh = _shove(session, name, s, mode, 0, state, on_line, cancel, time_budget)
        if sh is not None:
            p = sh["first"]
            p.update(steps=sh["steps"], pushed=sh["pushed"], reason=None, moved={},
                     preview=list(p["preview"]) + sh["pushed_preview"])
            p["summary"] = _summary(sh["first"]["preview"])
            p["collide"] = "shove"
        elif collide == "nudge":
            nd = _nudge(session, name, s, mode, t0 + PICK_SECONDS,
                        on_line, cancel, time_budget)
            if nd.get("plan") is not None:
                p = nd["plan"]
                p["collide"] = "nudge"
            elif nd.get("why"):
                p["reason"] = f"{p['reason']}; moving parts: {nd['why']}"
    p["time_s"] = round(time.time() - t0, 3)
    return p


def _route_sli(session, name, s, mode, on_line=None, cancel=None, time_budget=20.0,
               width=None, avoid=None, ends=None, wp=None) -> dict:
    """One SLI ``s`` ({"net", "a", "b"}) routed round everything drawn
    (walk around): the plan dict (see plan()). ``ends`` (a, b) route
    between these points instead of the SLI's ends, ``wp`` [(x, y)] adds
    a temporary pad of the net at each (a waypoint: it is routed to, never
    drawn); ``width`` / ``avoid`` as plan()."""
    from . import hybridroute as H
    t0 = time.time()
    settings = H.load_settings(session.library)
    R = session.freerouting_rules()
    proc_layers = H.layers_for(session, R)

    # an SLI to a header pin off the substrate is a header bond, not a track
    lay_b = session._boundary_layer()
    sb = session._boundary_bbox(session.library.get_cell(name), lay_b) if lay_b is not None else None
    if sb:
        off = [e for e in (s["a"], s["b"])
               if not (sb[0] <= e[0] <= sb[2] and sb[1] <= e[1] <= sb[3])]
        if off:
            return {"ok": False, "header": True, "net": s["net"], "a": s["a"], "b": s["b"],
                    "mode": mode, "engine": None, "preview": [], "tried": [], "cell": name,
                    "summary": _summary([]), "cost": 0.0, "routed": None, "mapping": None,
                    "reason": ("this SLI ends on a header pin off the substrate "
                               f"({off[0][0] / 1000:.2f}, {off[0][1] / 1000:.2f} mm) -- it is a "
                               "header bond, not a track (Tools > Bond Header Pins...)"),
                    "time_s": round(time.time() - t0, 3)}

    def attempt(m):
        """m: process (Autoroute's own layer mode and dielectric setting),
        2layer, xover or jumper -> (engine, routed, mapping, label)."""
        lay = {"process": proc_layers, "2layer": 2, "xover": 2, "jumper": 1}[m]
        design, mapping = H.export_design(
            session, name, layers=lay, max_jumpers=settings["max_jumpers"],
            jumper_cost=settings["jumper_cost"], crossover_cost=settings["crossover_cost"],
            grid=settings["grid"], ripup_passes=0, exclude_nets=[], keep_existing=True)
        if m in ("2layer", "xover") and mapping.get("local_diel", -1) < 0:
            raise LayoutError(f"{'2-layer' if m == '2layer' else 'crossover'} routing needs a "
                              "dielectric layer (Setup > Technology Properties) -- use the "
                              "jumper mode")
        # jumpers: the Wire Bond rules' min to max length (not Autoroute's
        # 0.5 - 3 mm clamp); lands the bond-finger size, never under the track
        from ..io.techfile import load_bond_rules
        br = load_bond_rules(session.library)
        line_w = float(width) if width else float(design["rules"]["conductor"]["minLineUm"])
        design["rules"]["jumper"] = {"minLengthUm": int(br["min_length"]),
                                     "maxLengthUm": int(br["max_length"])}
        design["rules"]["pads"]["jumperLandUm"] = int(round(max(
            line_w, float(R.get("bond_finger", 400) or 400))))
        if m == "2layer":
            mapping["full_dielectric"] = True
        elif m == "xover":
            mapping["full_dielectric"] = False
        ox, oy = mapping["origin"]
        ea, eb = ends or (s["a"], s["b"])
        design["routing"]["only"] = {"net": s["net"], "a": [ea[0] - ox, ea[1] - oy],
                                     "b": [eb[0] - ox, eb[1] - oy]}
        w_ = float(width) if width else float(design["routing"].get("netWidths", {}).get(
            s["net"], design["rules"]["conductor"]["minLineUm"]))
        if width:
            design["routing"].setdefault("netWidths", {})[s["net"]] = int(round(w_))
        for i, (x, y) in enumerate(wp or []):
            pid = f"__iroute_wp{i}"
            design.setdefault("substratePads", []).append(
                {"id": pid, "net": s["net"], "role": "EXTERNAL", "layer": "COND1",
                 "position": {"x": int(round(x - ox)), "y": int(round(y - oy))},
                 "widthUm": int(round(w_)), "heightUm": int(round(w_))})
            mapping.setdefault("pads", []).append(pid)        # routed to, never drawn
        if avoid:
            r1, r2 = _avoid_rects(avoid, ea, eb, (ox, oy), session._route_layers())
            ko = design["routing"].setdefault("keepouts", {})
            ko.setdefault("COND1", []).extend(r1)
            ko.setdefault("COND2", []).extend(r2)
            if mapping.get("local_keepouts") is not None:
                mapping["local_keepouts"] = list(mapping["local_keepouts"]) + r2
        engine, routed = _run_engine(session, design, mapping, m, on_line, cancel, time_budget)
        if m == "process":
            label = ("2layer" if mapping.get("full_dielectric") else
                     "xover" if lay >= 2 and mapping.get("local_diel", -1) >= 0 else "jumper")
        else:
            label = m
        return engine, routed, mapping, label

    from ..io.techfile import dielectric_layer_number
    has_diel = dielectric_layer_number(session.library) >= 0
    if mode == "auto":
        # the process's own crossing first -- vias under a full dielectric
        # sheet, else local crossovers -- and a jumper only where no
        # crossover fits (spec)
        order = []
        if proc_layers >= 2 and has_diel and settings.get("full_dielectric"):
            order.append(("2layer", "2layer"))
        if has_diel:
            order.append(("xover", "xover"))
        order.append(("jumper", "jumper"))
    else:
        order = [(mode, mode)]
    tried, result = [], None
    for m, _label in order:
        engine, routed, mapping, label = attempt(m)
        st = routed.get("stats") or {}
        if int(st.get("connections", 0)) == 0:
            # both ends are already one copper group for the router (pieces
            # of one pad -- a die's attach pad strips): nothing to route
            return {"ok": False, "joined": True, "net": s["net"], "a": s["a"], "b": s["b"],
                    "mode": label, "engine": engine, "preview": [], "tried": [label],
                    "cell": name, "summary": _summary([]), "cost": 0.0, "routed": routed,
                    "mapping": mapping,
                    "reason": ("already joined: the router counts both ends as one pad "
                               "(e.g. the strips of a die's attach pad) -- nothing to route"),
                    "time_s": round(time.time() - t0, 3)}
        ok = int(st.get("routed", 0)) >= 1 and not routed.get("unrouted")
        prev = _preview(routed, mapping)
        over = _jumper_over_part(prev, mapping)
        if over:
            ok = False
            routed.setdefault("unrouted", []).append(
                {"net": s["net"], "reason": f"its jumper would fly over {over} (not allowed)"})
        result = {"engine": engine, "routed": routed, "mapping": mapping,
                  "ok": ok and bool(prev), "mode": label, "preview": prev}
        tried.append(label)
        if result["ok"]:
            break
    summ = _summary(result["preview"])
    reason = None
    if not result["ok"]:
        un = result["routed"].get("unrouted") or []
        reason = "; ".join(str(u.get("reason") or u.get("message") or "") for u in un if isinstance(u, dict))
        reason = reason.strip("; ") or "no clear route for this connection with the other nets fixed"
    result.update(net=s["net"], a=s["a"], b=s["b"], summary=summ,
                  cost=cost(summ, {"crossover": settings["crossover_cost"],
                                   "jumper": settings["jumper_cost"]}),
                  reason=reason, tried=tried, cell=name, time_s=round(time.time() - t0, 3))
    return result


# --- alternatives and waypoints ---------------------------------------------------

#: an alternative keeps off an earlier route's corridor except this near the ends
AVOID_END_CLEAR = 800.0


def _trim(pts, d):
    """``pts`` cut back by ``d`` along its length from the start."""
    left = d
    for i in range(1, len(pts)):
        (x0, y0), (x1, y1) = pts[i - 1], pts[i]
        L = math.hypot(x1 - x0, y1 - y0)
        if L > left:
            f = left / L
            return [(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f)] + list(pts[i:])
        left -= L
    return []


def _avoid_rects(previews, a, b, origin, layers):
    """Keep-out rectangles (design coordinates) over the tracks of earlier
    plans' ``previews``, each cut back AVOID_END_CLEAR from its ends so the
    pads stay reachable: ([COND1 rects], [COND2 rects])."""
    ox, oy = origin
    la, _lb = layers
    r1, r2 = [], []
    for prev in previews or []:
        for q in prev:
            if q.get("pushed") or q["kind"] not in ("track", "crossover"):
                continue
            pts = _trim(list(q["points"]), AVOID_END_CLEAR)
            pts = _trim(pts[::-1], AVOID_END_CLEAR)[::-1]
            h = max(q["width"], q.get("diel_width") or 0) / 2.0
            for i in range(1, len(pts)):
                (x0, y0), (x1, y1) = pts[i - 1], pts[i]
                r = [int(math.floor(min(x0, x1) - h - ox)), int(math.floor(min(y0, y1) - h - oy)),
                     int(math.ceil(max(x0, x1) + h - ox)), int(math.ceil(max(y0, y1) + h - oy))]
                (r1 if q["kind"] == "track" and q["layer"] == la else r2).append(r)
    return r1, r2


def _route_waypoints(session, name, s, mode, wps, on_line, cancel, time_budget, width):
    """SLI ``s`` routed through ``wps`` in order, leg by leg (walking round;
    each leg drawn in a sandbox before the next is planned). A plan whose
    "steps" commit() replays."""
    pts = [tuple(s["a"])] + list(wps) + [tuple(s["b"])]
    steps, preview, first = [], [], None
    with _sandbox(session, name):
        for i in range(len(pts) - 1):
            wp = ([pts[i]] if i > 0 else []) + ([pts[i + 1]] if i < len(pts) - 2 else [])
            q = _route_sli(session, name, s, mode, on_line, cancel, time_budget, width=width,
                           ends=(pts[i], pts[i + 1]), wp=wp)
            if not q["ok"]:
                q.update(pushed=[], reason=f"leg {i + 1} of {len(pts) - 1} "
                                           f"(to {'the end' if i == len(pts) - 2 else 'waypoint ' + str(i + 1)}): "
                                           f"{q['reason']}")
                return q
            leg = dict(_slim(q), a=pts[i], b=pts[i + 1])
            _apply(session, leg)
            steps.append(("apply", leg))
            preview += q["preview"]
            first = first or q
    first = dict(first)
    summ = _summary(preview)
    first.update(steps=steps, preview=preview, summary=summ, pushed=[], cost=cost(summ),
                 a=s["a"], b=s["b"], waypoints=list(wps), reason=None)
    return first


# --- push and shove --------------------------------------------------------------

def _footprints(session, name, preview=None, sigs=None):
    """Copper a route occupies, as two shapely geometries (COND1, COND2 +
    dielectric) -- from a plan's ``preview`` or a drawn route's ``sigs``."""
    from shapely.geometry import LineString, Point, box
    from shapely.ops import unary_union
    from ..core.maskops import shape_to_shapely
    from ..io.techfile import dielectric_layer_number
    la, lb = session._route_layers()
    diel = dielectric_layer_number(session.library)
    c1, c2 = [], []
    for q in preview or []:
        if q["kind"] in ("jumper", "move"):
            continue                              # a bond in the air / a part move
        if q["kind"] in ("via", "land"):
            x, y = q["at"]
            h = max(1, q["width"]) / 2.0
            (c1 if q["layer"] == la or q["kind"] == "via" else c2).append(box(x - h, y - h, x + h, y + h))
            continue
        pts = q["points"]
        g = (LineString(pts) if len(pts) > 1 else Point(pts[0]))
        if q["kind"] == "crossover":
            c2.append(g.buffer(max(q.get("diel_width") or 0, q["width"]) / 2.0, cap_style=2))
            for e in (pts[0], pts[-1]):            # its COND1 contacts
                c1.append(Point(e).buffer(q["width"] / 2.0, cap_style=3))
        else:
            (c1 if q["layer"] == la else c2).append(g.buffer(q["width"] / 2.0))
    if sigs:
        cell = session.library.get_cell(name)
        for sh in cell.shapes:
            if _sig(sh) not in sigs or sh.layer not in (la, lb, diel):
                continue
            try:
                g = shape_to_shapely(sh)
            except Exception:
                continue
            if g is not None and not g.is_empty:
                (c1 if sh.layer == la else c2).append(g)
    return unary_union(c1) if c1 else None, unary_union(c2) if c2 else None


def _colliding(session, name, p, soft) -> list:
    """The soft routes (ids) the plan ``p`` runs into: their copper within
    the spacing of its copper on the same conductor."""
    R = session._rules_with_drc(session.freerouting_rules())
    clr = float(R.get("clearance", 150) or 150)
    a1, a2 = _footprints(session, name, preview=p["preview"])
    out = []
    for rid, r in soft.items():
        b1, b2 = _footprints(session, name, sigs=r["sigs"])
        if (a1 is not None and b1 is not None and a1.distance(b1) < clr) or \
                (a2 is not None and b2 is not None and a2.distance(b2) < clr):
            out.append(rid)
    return out


def _slim(p) -> dict:
    return {k: p.get(k) for k in ("routed", "mapping", "net", "a", "b", "mode", "cell")}


def _shove(session, name, s, mode, depth, state, on_line, cancel, time_budget):
    """Push other nets' interactive routes aside to make room for SLI ``s``
    (see the module doc). Returns {"first": the pick's own plan, "steps",
    "pushed": [nets], "pushed_preview"} or None when it can't be done
    within the limits. Leaves the design as it was."""
    if depth > SHOVE_DEPTH or time.time() > state["deadline"]:
        return None
    routes = live_routes(session, name)
    soft = {rid: r for rid, r in routes.items() if r["net"] != s["net"]}
    if not soft:
        return None
    # 1. the pick with every soft route out of the way: where it wants to go
    with _sandbox(session, name):
        for rid in soft:
            _remove_route(session, name, rid)
        p0 = _route_sli(session, name, s, mode, on_line, cancel, time_budget)
    if not p0["ok"]:
        return None                               # blocked by what can't move
    hit = _colliding(session, name, p0, soft)
    if not hit or state["moved"] + len(hit) > SHOVE_MAX_ITEMS:
        return None
    state["moved"] += len(hit)
    steps, pushed, pushed_preview = [], [], []
    with _sandbox(session, name):
        # 2. take out what it runs into, route the pick round the rest
        for rid in hit:
            _remove_route(session, name, rid)
            steps.append(("remove", rid))
        p1 = _route_sli(session, name, s, mode, on_line, cancel, time_budget)
        if not p1["ok"]:
            return None
        _apply(session, p1)
        steps.append(("apply", _slim(p1)))
        # 3. each pushed route again between its own ends, shortest first
        for rid in sorted(hit, key=lambda r_: math.dist(soft[r_]["a"], soft[r_]["b"])):
            if time.time() > state["deadline"]:
                return None
            r = soft[rid]
            try:
                t = pick_sli(session, name, sli=(*r["a"], *r["b"]), net=r["net"])
            except LayoutError:
                continue                          # joined some other way already
            if t["net"] != r["net"]:
                continue
            q = _route_sli(session, name, t, "auto", on_line, cancel, time_budget)
            if q["ok"]:
                _apply(session, q)
                steps.append(("apply", _slim(q)))
                pushed.append(r["net"])
                pushed_preview += [dict(x, pushed=True) for x in q["preview"]]
                continue
            sub = _shove(session, name, t, "auto", depth + 1, state, on_line, cancel, time_budget)
            if sub is None:
                return None
            _replay(session, name, sub["steps"])
            steps += sub["steps"]
            pushed += [r["net"]] + sub["pushed"]
            pushed_preview += [dict(x, pushed=True) for x in sub["first"]["preview"]] + \
                sub["pushed_preview"]
        if session.find_shorts(name):
            return None                           # never hand back a short
    return {"first": p1, "steps": steps, "pushed": pushed, "pushed_preview": pushed_preview}


# --- moving parts (nudge) ---------------------------------------------------------

def _pick_tids(design, mapping, s):
    """The pick's two terminal ids (one in each copper group it joins)."""
    from . import shape_router as SR
    ox, oy = mapping["origin"]
    d = dict(design)
    d["routing"] = dict(design["routing"])
    d["routing"]["only"] = {"net": s["net"], "a": [s["a"][0] - ox, s["a"][1] - oy],
                            "b": [s["b"][0] - ox, s["b"][1] - oy]}
    P = SR.ShapeProblem(d)
    gs = P.groups.get(s["net"]) or []
    if len(gs) != 2:
        return None, None

    def best(g, pt):
        x, y = pt[0] - ox, pt[1] - oy
        return min(g, key=lambda t: SR._rect_dist(t.rect, x, y)).tid
    return best(gs[0], s["a"]), best(gs[1], s["b"])


def _nudge(session, name, s, mode, deadline, on_line, cancel, time_budget) -> dict:
    """Move unlocked parts to let SLI ``s`` through (see the module doc):
    {"plan": a plan with "steps" and "moved"} or {"why": text}."""
    from shapely.geometry import box
    from . import hybridroute as H
    from . import nudge as NG
    from ..core.maskops import shape_to_shapely
    from ..core.shapes import Path
    lib = session.library
    cell = lib.get_cell(name)
    S = H.load_settings(lib)
    max_move = float(S.get("nudge_max", 500.0) or 500.0)
    design, mapping = H.export_design(session, name, layers=2, ripup_passes=0,
                                      exclude_nets=[], keep_existing=True)
    ox, oy = mapping["origin"]
    ta, tb = _pick_tids(design, mapping, s)
    if ta is None:
        return {"why": "the SLI's ends are not two groups of the net"}
    feats = NG.features(design)
    la, lb = session._route_layers()
    routes = live_routes(session, name)
    route_of = {sig: rid for rid, r in routes.items() for sig in r["sigs"]}
    # what copper sits on each part: interactive routes can follow it,
    # anything else pins the part where it is
    tracks = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer in (la, lb)
              and not getattr(sh, "pin", "")]
    tgeo = [(sh, shape_to_shapely(sh)) for sh in tracks]
    on_part, pinned = {}, set()
    for f in feats:
        if f["owner"] is None or f["kind"] != "pad":
            continue
        r = f["rect"]
        g = box(r[0] + ox, r[1] + oy, r[2] + ox, r[3] + oy)
        for sh, tg in tgeo:
            if tg is not None and tg.intersects(g):
                rid = route_of.get(_sig(sh))
                if rid is None:
                    pinned.add(f["owner"])
                else:
                    on_part.setdefault(f["owner"], set()).add(rid)
    locked = set(session.locked_parts(name)) | pinned
    traces = [(t["net"], float(t["widthUm"]), [(q["x"], q["y"]) for q in t["points"]])
              for t in design["routing"].get("fixedTraces") or []]
    pl = NG.plan(design, [{"net": s["net"], "from": ta, "to": tb}], locked=locked,
                 max_move=max_move, traces=traces)
    moves = {r: (float(dx), float(dy)) for r, (dx, dy) in pl["moves"].items()}
    if not moves:
        why = "; ".join(pl["why"][-2:]) or "no unlocked part in the way can move"
        if pinned:
            why += f" (pinned by non-interactive tracks: {', '.join(sorted(pinned))})"
        return {"why": why}
    if time.time() > deadline - 1.0:
        return {"why": "out of time"}
    clr = float(session._rules_with_drc(session.freerouting_rules()).get("clearance", 150))
    take_out = sorted({rid for ref in moves for rid in on_part.get(ref, ())})
    steps = [("remove", rid) for rid in take_out] + [("move", {r: list(v) for r, v in moves.items()})]
    with _sandbox(session, name):
        _replay(session, name, steps)
        # a moved part keeps the spacing to every other net's fixed copper
        by = {r.label: r for r in cell.srefs if r.label}
        for ref in moves:
            ref_ = by.get(ref)
            bb = H._world_bbox(lib, ref_, (la,)) if ref_ is not None else None
            if bb is None:
                continue
            pg = box(*bb)
            for sh in cell.shapes:
                if isinstance(sh, Path) and sh.layer == la and not getattr(sh, "pin", ""):
                    g = shape_to_shapely(sh)
                    if g is not None and g.distance(pg) < clr - 0.5 and not g.intersects(pg):
                        return {"why": f"moving {ref} would bring it within {clr:.0f} um of a track"}
        if time.time() > deadline:
            return {"why": "out of time"}
        p1 = _route_sli(session, name, s, mode, on_line, cancel, time_budget)
        if not p1["ok"]:
            return {"why": "the moves (" + ", ".join(
                f"{r} {dx / 1000:+.2f},{dy / 1000:+.2f} mm" for r, (dx, dy) in moves.items())
                + ") don't open a way"}
        _apply(session, p1)
        steps.append(("apply", _slim(p1)))
        pushed, pushed_preview = [], []
        for rid in take_out:
            r = routes[rid]
            if time.time() > deadline:
                return {"why": "out of time re-routing the moved parts' routes"}
            try:
                t = pick_sli(session, name, sli=(*r["a"], *r["b"]), net=r["net"])
            except LayoutError:
                continue
            if t["net"] != r["net"]:
                continue
            q = _route_sli(session, name, t, "auto", on_line, cancel, time_budget)
            if not q["ok"]:
                return {"why": f"after the move {r['net']} could not be routed again"}
            _apply(session, q)
            steps.append(("apply", _slim(q)))
            pushed.append(r["net"])
            pushed_preview += [dict(x, pushed=True) for x in q["preview"]]
        if session.find_shorts(name):
            return {"why": "the moves would short"}
    moved_preview = []
    by = {r.label: r for r in cell.srefs if r.label}
    for ref, (dx, dy) in moves.items():
        ref_ = by.get(ref)
        bb = H._world_bbox(lib, ref_) if ref_ is not None else None
        if bb:
            moved_preview.append({"kind": "move", "ref": ref, "layer": la, "width": 0,
                                  "box": [bb[0] + dx, bb[1] + dy, bb[2] + dx, bb[3] + dy],
                                  "from": list(bb), "dx": dx, "dy": dy})
    p1 = dict(p1)
    p1.update(steps=steps, pushed=pushed, moved=moves, reason=None,
              preview=list(p1["preview"]) + pushed_preview + moved_preview)
    p1["summary"] = _summary(p1["preview"])
    return {"plan": p1}


# --- commit -----------------------------------------------------------------------

def _apply(session, p) -> set:
    """Draw one routed result into the cell (no undo step of its own),
    lock it and record it as a route. Returns its shape signatures."""
    from . import hybridroute as H
    name = p["cell"]
    cell = session.library.get_cell(name)
    before = {_sig(sh) for sh in cell.shapes}
    lock0 = live_locked(session, name)
    H.apply_routed(session, p["routed"], p["mapping"], remove_existing=False)
    new = {_sig(sh) for sh in cell.shapes} - before
    # what it drew is the interactive route's, not the last Autoroute's
    try:
        added = json.loads(session.library.tech_params.get(H.ADDED_KEY) or "{}")
    except ValueError:
        added = {}
    if name in added:
        added[name] = [x for x in added[name] if tuple(int(v) for v in x) not in new]
        session.library.tech_params[H.ADDED_KEY] = json.dumps(added)
    _save_locked(session.library, name, lock0 | new)
    if new:
        routes = _load_routes(session.library, name)
        routes[_rid(new)] = {"net": p["net"], "a": list(p["a"]), "b": list(p["b"]),
                             "mode": p.get("mode"), "sigs": sorted(list(x) for x in new)}
        _save_routes(session.library, name, routes)
    return new


def _replay(session, name, steps) -> dict:
    out = {"removed": 0, "drawn": 0, "moved": []}
    for kind, arg in steps:
        if kind == "remove":
            out["removed"] += _remove_route(session, name, arg)
        elif kind == "move":
            from . import nudge as NG
            out["moved"] += NG.apply(session, name, {r: tuple(v) for r, v in arg.items()})["moved"]
        else:
            out["drawn"] += len(_apply(session, arg))
    return out


def commit(session, p: dict) -> dict:
    """Draw a plan() result -- with whatever it pushes aside -- as one
    undo step, and lock what it drew."""
    if not p.get("ok"):
        raise LayoutError(f"nothing to draw: {p.get('reason') or 'the route failed'}")
    name = p["cell"]
    with session._batch():
        if p.get("steps"):
            r = _replay(session, name, p["steps"])
            st = {"locked": r["drawn"], "removed": r["removed"], "moved": r["moved"]}
        else:
            st = {"locked": len(_apply(session, p)), "removed": 0, "moved": []}
    session._notify()
    st["net"] = p["net"]
    st["pushed"] = list(p.get("pushed") or [])
    return st


def route(session, at=None, sli=None, net=None, mode="auto", cell_name=None,
          on_line=None, cancel=None, collide="nudge") -> dict:
    """plan() then commit() when it routed: the result of plan() plus
    "drawn" (commit's counts) or "drawn": None."""
    p = plan(session, at=at, sli=sli, net=net, mode=mode, cell_name=cell_name,
             on_line=on_line, cancel=cancel, collide=collide)
    p["drawn"] = commit(session, p) if p["ok"] else None
    return p

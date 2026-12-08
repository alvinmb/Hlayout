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
         avoid=None, waypoints=None, move=None, fix=None, partial: bool = True) -> dict:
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
    pass through, in order (routed leg by leg, walking round).
    ``move`` / ``fix``: what the user lets move / holds still -- parts by
    ref ("Q8"), interactive routes by id or all of a net's ("net:GND"). With
    anything in ``move`` only those may move (shove pushes only those
    routes, nudge moves only those parts); ``fix`` never moves; neither
    given: automatic. ``partial`` (default): when it can't get all the way,
    "partial" holds a plan that gets as far as it can (from whichever end
    gets nearer) -- commit() it to route part way; the rest stays an SLI."""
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
    allow, hold = _items(session, name, move), _items(session, name, fix) or set()
    p = _route_sli(session, name, s, mode, on_line, cancel, time_budget, width=width,
                   avoid=avoid)
    p["pushed"] = []
    p["moved"] = {}
    if not p["ok"] and collide in ("shove", "nudge") and not p.get("joined") \
            and not p.get("header"):
        state = {"moved": 0, "deadline": t0 + SHOVE_SECONDS}
        sh = _shove(session, name, s, mode, 0, state, on_line, cancel, time_budget,
                    allow=allow, hold=hold)
        if sh is not None:
            p = sh["first"]
            p.update(steps=sh["steps"], pushed=sh["pushed"], reason=None, moved={},
                     preview=list(p["preview"]) + sh["pushed_preview"])
            p["summary"] = _summary(sh["first"]["preview"])
            p["collide"] = "shove"
        elif collide == "nudge":
            nd = _nudge(session, name, s, mode, t0 + PICK_SECONDS,
                        on_line, cancel, time_budget, allow=allow, hold=hold)
            if nd.get("plan") is not None:
                p = nd["plan"]
                p["collide"] = "nudge"
            elif nd.get("why"):
                p["reason"] = f"{p['reason']}; moving parts: {nd['why']}"
    if not p["ok"] and partial and not p.get("joined") and not p.get("header"):
        try:
            p["partial"] = _part_way(session, name, s, mode, on_line, cancel, time_budget, width)
        except Exception as e:                    # never lose the answer over it
            p["partial"] = None
            p["partial_error"] = str(e)
    p["time_s"] = round(time.time() - t0, 3)
    return p


def _items(session, name, items):
    """``move`` / ``fix`` as {("part", ref), ("route", id)}; None when not given."""
    if items is None:
        return None
    if isinstance(items, str):
        items = [t for t in items.replace(";", ",").split(",") if t.strip()]
    routes = live_routes(session, name)
    out = set()
    for it in items:
        if isinstance(it, (tuple, list)) and len(it) == 2:
            out.add((str(it[0]), str(it[1])))
            continue
        t = str(it).strip()
        if t.lower().startswith("net:"):
            out |= {("route", rid) for rid, r in routes.items() if r["net"] == t[4:]}
        elif t in routes:
            out.add(("route", t))
        else:
            out.add(("part", t))
    return out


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
        # an SLI end chosen by hand (Edit > Move SLI End): the route starts
        # / ends exactly there
        try:
            from .sli_anchor import anchors as _anchors
            anc = _anchors(session, name).get(s["net"]) or []
        except Exception:
            anc = []
        for key, e in (("anchor_a", ea), ("anchor_b", eb)):
            if any(abs(e[0] - x) <= 2 and abs(e[1] - y) <= 2 for x, y in anc):
                design["routing"]["only"][key] = [e[0] - ox, e[1] - oy]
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


def _shove(session, name, s, mode, depth, state, on_line, cancel, time_budget,
           allow=None, hold=frozenset()):
    """Push other nets' interactive routes aside to make room for SLI ``s``
    (see the module doc). Returns {"first": the pick's own plan, "steps",
    "pushed": [nets], "pushed_preview"} or None when it can't be done
    within the limits. Leaves the design as it was."""
    if depth > SHOVE_DEPTH or time.time() > state["deadline"]:
        return None
    routes = live_routes(session, name)
    soft = {rid: r for rid, r in routes.items() if r["net"] != s["net"]
            and ("route", rid) not in hold and (allow is None or ("route", rid) in allow)}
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
            sub = _shove(session, name, t, "auto", depth + 1, state, on_line, cancel, time_budget,
                         allow=allow, hold=hold)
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


# --- part way ---------------------------------------------------------------------

#: a part-way route has to get at least this much (um) nearer the far end
PART_WAY_MIN = 500.0


def _part_way(session, name, s, mode, on_line, cancel, time_budget, width):
    """As far as SLI ``s`` can get: from each end, the 1st-conductor cells
    the net can reach (walking round everything drawn), the one nearest the
    other end, and a route to it (a loose end there). The better of the two
    ends, as a plan with "partial": True, "stop", "got_um", "left_um" --
    or None when neither end gets PART_WAY_MIN nearer."""
    import numpy as np
    from scipy import ndimage
    from . import hybridroute as H
    from . import pathfinder as PF
    design, mapping = H.export_design(session, name, layers=1 if mode == "jumper" else 2,
                                      ripup_passes=0, exclude_nets=[], keep_existing=True)
    ox, oy = mapping["origin"]
    design["routing"]["only"] = {"net": s["net"], "a": [s["a"][0] - ox, s["a"][1] - oy],
                                 "b": [s["b"][0] - ox, s["b"][1] - oy]}
    m = PF.route(design, local_dielectric=False, cond2_keepouts=mapping.get("local_keepouts"),
                 _maps_only=True)
    if not m["nets"]:
        return None
    G, P = m["G"], m["P"]
    net = m["nets"][0]
    a1 = np.array(m["allow"][net][0], bool).reshape(G.ny, G.nx)
    lab, _n = ndimage.label(a1)
    groups = P.groups.get(net) or []
    if len(groups) != 2:
        return None
    full = math.dist(s["a"], s["b"])
    best = None
    for gi, (frm, to) in enumerate(((s["a"], s["b"]), (s["b"], s["a"]))):
        g = groups[0] if math.dist(groups[0][0].centre, (frm[0] - ox, frm[1] - oy)) <= \
            math.dist(groups[1][0].centre, (frm[0] - ox, frm[1] - oy)) else groups[1]
        cells = {k for t in g for k in G.idxs(*t.centre)}
        labs = {int(lab.ravel()[k]) for k in cells} - {0}
        if not labs:
            continue
        reach = np.isin(lab, list(labs))
        tx, ty = to[0] - ox, to[1] - oy
        d = np.where(reach, np.hypot(G.X - tx, G.Y - ty), np.inf)
        k = int(np.argmin(d))
        left = float(d.ravel()[k])
        if not np.isfinite(left) or full - left < PART_WAY_MIN:
            continue
        x, y = G.xy(k)
        stop = (round(x + ox), round(y + oy))
        q = _route_sli(session, name, s, mode, on_line, cancel, time_budget, width=width,
                       ends=(frm, stop), wp=[stop])
        if q["ok"] and (best is None or left < best["left_um"]):
            q = dict(q, partial=True, stop=stop, frm=tuple(frm), got_um=round(full - left),
                     left_um=round(left), a=tuple(frm), b=stop)
            best = q
    return best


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


def _nudge(session, name, s, mode, deadline, on_line, cancel, time_budget,
           allow=None, hold=frozenset()) -> dict:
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
    on_part, on_pid, pinned = {}, {}, set()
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
                    if f.get("pid"):                 # a bond finger may slide alone
                        on_pid.setdefault(f["pid"], set()).add(rid)
    # the user's say: fixed parts, parts carrying a fixed route, and -- when
    # anything is marked movable -- every part not marked
    held_routes = {rid for k, rid in hold if k == "route"}
    pinned |= {ref for ref, rids in on_part.items() if rids & held_routes}
    locked = set(session.locked_parts(name)) | pinned | {ref for k, ref in hold if k == "part"}
    if allow is not None:
        mine = {ref for k, ref in allow if k == "part"}
        locked |= {f["owner"] for f in feats if f["owner"] is not None and f["owner"] not in mine}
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
    take_out = sorted({rid for ref in moves for rid in on_part.get(ref, ())}
                      | {rid for k in moves for rid in on_pid.get(k, ())})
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


# --- counting and ripping up ------------------------------------------------------

def count(session, cell_name: Optional[str] = None) -> dict:
    """How many SLIs are left: {"total", "nets": n nets with one,
    "by_net": {net: n}} (no-connect nets left out, as slis())."""
    by = {}
    for x in slis(session, cell_name):
        by[x["net"]] = by.get(x["net"], 0) + 1
    return {"total": sum(by.values()), "nets": len(by),
            "by_net": dict(sorted(by.items(), key=lambda kv: (-kv[1], kv[0])))}


def _route_at(session, name, at, tol):
    """The live interactive route with copper within ``tol`` of ``at``
    (the nearest), or None."""
    from shapely.geometry import Point
    from ..core.maskops import shape_to_shapely
    pt = Point(at)
    cell = session.library.get_cell(name)
    routes = live_routes(session, name)
    owner = {sig: rid for rid, r in routes.items() for sig in r["sigs"]}
    best, bd = None, tol
    for sh in cell.shapes:
        rid = owner.get(_sig(sh))
        if rid is None:
            continue
        try:
            g = shape_to_shapely(sh)
        except Exception:
            continue
        if g is None:
            continue
        d = g.distance(pt)
        if d <= bd:
            best, bd = rid, d
    return best


def item_at(session, at, cell_name: Optional[str] = None, tol: float = 100.0):
    """What the user clicked, for marking it movable / fixed: ("route",
    id, net) for an interactive route, ("part", ref, ref) for a placed
    part (the smallest one under the point), ("track", None, None) for
    other copper (it can't be moved), or None."""
    from .hybridroute import _world_bbox
    name = cell_name or session.current_cell_name
    rid = _route_at(session, name, at, tol)
    if rid is not None:
        return ("route", rid, live_routes(session, name)[rid]["net"])
    cell = session.library.get_cell(name)
    best = None
    for r in cell.srefs:
        if not r.label:
            continue
        bb = _world_bbox(session.library, r)
        if bb and bb[0] - tol <= at[0] <= bb[2] + tol and bb[1] - tol <= at[1] <= bb[3] + tol:
            area = (bb[2] - bb[0]) * (bb[3] - bb[1])
            if best is None or area < best[0]:
                best = (area, r.label)
    if best is not None:
        return ("part", best[1], best[1])
    try:
        if _chain_ends(cell, session._route_layers(), at, tol) is not None:
            return ("track", None, None)
    except Exception:
        pass
    return None


def item_boxes(session, items, cell_name: Optional[str] = None) -> list:
    """World boxes to outline for marked items: [(kind, id, box)]."""
    from .hybridroute import _world_bbox
    name = cell_name or session.current_cell_name
    cell = session.library.get_cell(name)
    by = {r.label: r for r in cell.srefs if r.label}
    routes = live_routes(session, name)
    out = []
    for kind, ident in items:
        if kind == "part" and ident in by:
            bb = _world_bbox(session.library, by[ident])
            if bb:
                out.append((kind, ident, bb))
        elif kind == "route" and ident in routes:
            for sh in cell.shapes:
                if _sig(sh) in routes[ident]["sigs"]:
                    out.append((kind, ident, sh.bbox()))
    return out


def _chain_ends(cell, layers, at, tol, pads=(), vias=()):
    """The connection a track under ``at`` belongs to: follow it both ways
    while exactly one other track touches the end it reaches -- a corner,
    or the same point on the other conductor through a via / crossover
    contact (``vias``: their centres) -- and stop at anything else: a pad
    (``pads``: pin boxes), a branch, a T-junction (another track ending on
    this one's side), a loose end. Copper touching counts, not exact
    coordinates. Returns {"ends": (A, B), "tracks", "joints"} or None."""
    from ..core.shapes import Path
    tracks = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer in layers
              and not getattr(sh, "pin", "") and len(sh.points) >= 2]
    if not tracks:
        return None

    def dseg(p, t):
        return min(_pt_seg(p[0], p[1], *t.points[i - 1], *t.points[i])
                   for i in range(1, len(t.points)))
    best, bd = None, None
    for t in tracks:
        d = dseg(at, t) - t.width / 2.0
        if bd is None or d < bd:
            best, bd = t, d
    if best is None or bd > tol:
        return None
    via_pts = [tuple(v) for v in vias]

    def at_via(p):
        return any(math.hypot(p[0] - v[0], p[1] - v[1]) < 2.0 for v in via_pts)

    def on_pad(p):
        return any(b[0] - 1 <= p[0] <= b[2] + 1 and b[1] - 1 <= p[1] <= b[3] + 1 for b in pads)

    def touching_end(t, p):
        """Other tracks whose copper reaches the end ``p`` of ``t``."""
        out = []
        for u in tracks:
            if u is t:
                continue
            if u.layer != t.layer and not at_via(p):
                continue
            if dseg(p, u) <= (u.width + (t.width if u.layer == t.layer else 0)) / 2.0 + 1.0:
                out.append(u)
        return out

    def tees(t):
        """Points on ``t``'s side where another track ends (a T-junction),
        as (arc position along t, (x, y))."""
        from ..core.ripup import _arclen, _seg_proj
        S = _arclen(t.points)
        out = []
        for u in tracks:
            if u is t or u.layer != t.layer:
                continue
            for e in (u.points[0], u.points[-1]):
                if min(math.hypot(e[0] - q[0], e[1] - q[1]) for q in (t.points[0], t.points[-1])) \
                        <= (u.width + t.width) / 2.0 + 1.0:
                    continue                      # meets t at an end, not its side
                for i in range(1, len(t.points)):
                    tt, d, xy = _seg_proj(e, t.points[i - 1], t.points[i])
                    if d <= t.width / 2.0 + 1.0:
                        out.append((S[i - 1] + tt * (S[i] - S[i - 1]), xy))
                        break
        return sorted(out)

    def pos(t, p):
        from ..core.ripup import _arclen, _seg_proj
        S = _arclen(t.points)
        best_ = None
        for i in range(1, len(t.points)):
            tt, d, _xy = _seg_proj(p, t.points[i - 1], t.points[i])
            if best_ is None or d < best_[0]:
                best_ = (d, S[i - 1] + tt * (S[i] - S[i - 1]))
        return best_[1]

    chain, joints, cut = {id(best): best}, [], [False]

    def walk(t, p, frm):
        """From arc position ``frm`` on t towards its end ``p``."""
        while True:
            tp = pos(t, p)
            ahead = [(abs(q - frm), xy) for q, xy in tees(t)
                     if (tp - frm) * (q - frm) > 0 and abs(q - frm) < abs(tp - frm)]
            if ahead:
                cut[0] = True
                return min(ahead)[1]              # stop at the T-junction
            if on_pad(p):
                return p
            nb = touching_end(t, p)
            if len(nb) != 1 or id(nb[0]) in chain:
                return p
            u = nb[0]
            ue = min((tuple(u.points[0]), tuple(u.points[-1])),
                     key=lambda e: math.hypot(e[0] - p[0], e[1] - p[1]))
            if math.hypot(ue[0] - p[0], ue[1] - p[1]) > (u.width + t.width) / 2.0 + 1.0:
                return p                          # p lands on u's side: a T
            joints.append((int(round(p[0])), int(round(p[1]))))
            joints.append((int(round(ue[0])), int(round(ue[1]))))
            chain[id(u)] = u
            t, frm = u, pos(u, ue)
            p = tuple(u.points[-1]) if ue == tuple(u.points[0]) else tuple(u.points[0])
    c0 = pos(best, at)
    A = walk(best, tuple(best.points[0]), c0)
    B = walk(best, tuple(best.points[-1]), c0)
    A = (int(round(A[0])), int(round(A[1])))
    B = (int(round(B[0])), int(round(B[1])))
    if A == B and len(chain) == 1:
        return None
    return {"ends": (A, B), "tracks": list(chain.values()), "joints": joints, "cut": cut[0]}


def _drop_bare_strips(session, name) -> int:
    """Local dielectric strips with no 2nd-conductor copper over them any
    more (their crossover was ripped up): taken out. Returns how many."""
    from shapely.geometry import box
    from shapely.ops import unary_union
    from ..core.maskops import shape_to_shapely
    from ..io.techfile import dielectric_layer_number
    diel = dielectric_layer_number(session.library)
    if diel < 0:
        return 0
    cell = session.library.get_cell(name)
    _la, lb = session._route_layers()
    fill = getattr(session, "DIELECTRIC_FILL_DATATYPE", None)
    c2 = [shape_to_shapely(sh) for sh in cell.shapes if sh.layer == lb]
    c2 = unary_union([g for g in c2 if g is not None]) if c2 else None
    keep, n = [], 0
    for sh in cell.shapes:
        if sh.layer == diel and fill is not None and getattr(sh, "datatype", 0) == fill:
            g = shape_to_shapely(sh)
            # a strip, not a full sheet: narrow one way
            b = g.bounds if g is not None else None
            if b and min(b[2] - b[0], b[3] - b[1]) < 3000 and (c2 is None or not g.intersects(c2)):
                n += 1
                continue
        keep.append(sh)
    if n:
        cell.shapes[:] = keep
    return n


def ripup(session, at, cell_name: Optional[str] = None, tol: Optional[float] = None) -> dict:
    """Rip up the one connection under the point ``at`` (one undo step):
    an interactive route there goes whole (tracks, crossover, dielectric
    strip, contacts, jumper lands and bond); any other track is taken out
    from that track to the nearest pad or T-junction each way, through
    vias and crossover contacts (Session.rip_up_between), and a dielectric
    strip left with no crossover over it goes too. The SLI comes back.
    Returns {"net", "kind": "route" | "track", "removed", ...}."""
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell; call new_cell()/use_cell() first")
    if tol is None:
        tol = 100.0
    rid = _route_at(session, name, at, tol)
    if rid is not None:
        net = live_routes(session, name)[rid]["net"]
        with session._batch():
            n = _remove_route(session, name, rid)
            strips = _drop_bare_strips(session, name)
        session._notify()
        return {"net": net, "kind": "route", "removed": n, "strips": strips}
    cell = session.library.get_cell(name)
    la, lb = session._route_layers()
    pads, vias = [], []
    try:
        # every pad the router knows -- substrate pads, bond fingers, part
        # pins -- plus the tracer's named pins, in world coordinates
        from . import hybridroute as H
        from . import shape_router as SR
        d_, m_ = H.export_design(session, name, layers=2, ripup_passes=0, exclude_nets=[],
                                 keep_existing=False)
        ox, oy = m_["origin"]
        rects = [SR._rect_of_pad(q) for q in d_.get("substratePads") or []]
        for c in d_.get("components") or []:
            for k in ("pinA", "pinB"):
                if c.get(k):
                    rects.append(SR._comp_pin_rect(c, c[k]))
        pads = [(r[0] + ox, r[1] + oy, r[2] + ox, r[3] + oy) for r in rects]
    except Exception:
        pads = []
    try:
        tr0 = session.net_tracer(cell_name=name)
        pads += [tuple(tr0.pin_box(p)) for p in tr0.pin_node if tr0.pin_box(p)]
    except Exception:
        pass
    try:
        from ..io.specctra import find_vias
        vias = [(x, y) for x, y, _w in find_vias(cell, (la, lb))]
    except Exception:
        vias = []
    ch = _chain_ends(cell, (la, lb), at, tol, pads=pads, vias=vias)
    if ch is None:
        raise LayoutError(f"no track at ({at[0] / 1000:.3f}, {at[1] / 1000:.3f}) mm -- "
                          "click on a track or a route")
    from ..io.techfile import dielectric_layer_number
    diel = dielectric_layer_number(session.library)
    net = None
    try:
        from ..io.techfile import load_net_names
        tr = session.net_tracer(cell_name=name).trace_point(at[0], at[1], tol=tol)
        if tr is not None:
            tr.name_from(load_net_names(session.library))
            net = tr.name if tr.name not in (None, "unnamed") else None
    except Exception:
        net = None
    joints = {tuple(j) for j in ch["joints"]}
    via_sites = {(int(round(x)), int(round(y))) for x, y in vias}
    from ..core.shapes import Path
    try:
        blay = session._bond_layer()
    except Exception:
        blay = -1
    bond_ends = [tuple(p) for sh in cell.shapes
                 if isinstance(sh, Path) and sh.layer == blay for p in sh.points]

    def joint_part(sh):
        # a flat via / crossover contact at a joint of the connection: a
        # square pad on a conductor (or its window on the dielectric)
        # centred on the joint, no pin. A pad on the 1st conductor alone is
        # a via only with its twin on the 2nd (find_vias): a bond finger is
        # square-ish too and sits where two tracks meet -- it stays, as does
        # anything a wire bond lands on
        if getattr(sh, "pin", "") or sh.layer not in (la, lb, diel) or hasattr(sh, "width"):
            return False
        x0, y0, x1, y1 = sh.bbox()
        if abs((x1 - x0) - (y1 - y0)) > max(2, 0.02 * (x1 - x0)) or x1 - x0 > 5000:
            return False
        c = (int(round((x0 + x1) / 2)), int(round((y0 + y1) / 2)))
        if c not in joints:
            return False
        if any(x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1 for p in bond_ends):
            return False
        if sh.layer == la and c not in via_sites:
            return False
        return True
    if ch.get("cut"):
        # it stops partway along a track (a T-junction there): cut the
        # tracks exactly at the two stops, as Rip Up and Reroute does
        with session._batch():
            res = session.rip_up_between(ch["ends"][0], ch["ends"][1], cell_name=name, tol=1.0)
            res["strips"] = _drop_bare_strips(session, name)
        session._notify()
        res.update(kind="track", removed=int(res.get("tracks") or 0), ends=list(ch["ends"]),
                   net=res.get("net") or net)
        return res
    gone = {id(t) for t in ch["tracks"]}
    with session._batch():
        keep, vias = [], set()
        for sh in cell.shapes:
            if id(sh) in gone:
                continue
            if joints and joint_part(sh):
                x0, y0, x1, y1 = sh.bbox()
                vias.add((int(round((x0 + x1) / 2)), int(round((y0 + y1) / 2))))
                continue
            keep.append(sh)
        cell.shapes[:] = keep
        strips = _drop_bare_strips(session, name)
        if vias and diel >= 0 and session._has_full_dielectric(cell, diel):
            try:
                session.generate_dielectric(cell_name=name)
            except Exception:
                pass
    session._notify()
    return {"net": net, "kind": "track", "removed": len(gone), "vias": sorted(vias),
            "strips": strips, "ends": list(ch["ends"])}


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
    # its pieces end to end become one Path (one trace to edit later)
    try:
        from .jointracks import join_tracks
        sm = join_tracks(session, name, only=new, update_meta=False)["sig_map"]
        new = {_sig(sh) for sh in cell.shapes} - before if sm else new
    except Exception:
        pass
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
          on_line=None, cancel=None, collide="nudge", width=None, waypoints=None,
          move=None, fix=None, partial=False) -> dict:
    """plan() then commit() when it routed: the result of plan() plus
    "drawn" (commit's counts) or "drawn": None. With ``partial`` a pick that
    can't get all the way is drawn part way ("part_way": True)."""
    p = plan(session, at=at, sli=sli, net=net, mode=mode, cell_name=cell_name,
             on_line=on_line, cancel=cancel, collide=collide, width=width,
             waypoints=waypoints, move=move, fix=fix, partial=partial)
    if not p["ok"] and partial and p.get("partial"):
        q = dict(p["partial"])
        q["part_way"], q["reason_full"] = True, p["reason"]
        q["drawn"] = commit(session, q)
        return q
    p["drawn"] = commit(session, p) if p["ok"] else None
    return p

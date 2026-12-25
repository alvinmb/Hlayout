# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Place and Route: one conductor, chip and wire, placed and routed together.

Auto Place scores a placement by its straight lines, Autoroute then does
what it can with it; on one conductor, where every crossing is a wire-bond
jumper and every gap holds a track or two, the straight lines say too little.
Here the board is always routed. A move -- shift, turn, swap -- takes the
part off, sets it down, and re-routes just the nets it disturbed with the
planar router's negotiation (hlayout.scripting.planar_router); the routing's
own cost (track, jumpers, connections with no way or still overlapping)
says whether the move stays (simulated annealing).

  1. starts     the placement as it is, and Auto Place seeds from the netlist
                (straight-line placer), each routed coarsely; the best go on
  2. anneal     moves scored by real routing on a coarse grid
  3. final      the best placement drawn, exported again from the cell (so
                what is routed is what is there) and routed on the fine grid

Parts move with everything they own: a die takes its bond wires, fingers and
attach pad, turned with it, as Auto Place's carry_bonds draws them. Locked
parts and the header pads never move. Copper of two parts never comes nearer
than the conductor spacing, no part goes under another's bond wires; where
the start breaks that already, a move may only make it better.

Session.place_and_route(), command PLACEROUTE, and headless:

    python -m hlayout.scripting.place_route board.gds --netlist board.net \\
        --out routed.gds --minutes 5
"""
import math
import os
import random
import time
from typing import Dict, List, Optional

import numpy as np

from ..core.autoplace import mst, rot_pt
from ..core.errors import LayoutError
from . import planar_router as PR

DEFAULTS = {
    "minutes": 5.0,          # annealing time (per worker; they run side by side)
    "seeds": 4,              # Auto Place starts tried besides the placement as it is
    "workers": 1,            # processes, each annealing its own start
    "coarse": 200.0,         # um, grid while placing
    "fine": 100.0,           # um, grid of the final route
    "jumper_cost": 8000.0,   # um of track a wire-bond jumper is worth
    "open_cost": 60000.0,    # um of track a connection with no way is worth
    "step": 0.0,             # placement step; 0 = the Auto Place grid
    "seed": 0,
    "fresh": False,          # True: start from Auto Place only, not from what is on the board
}


def _turn(r, rot):
    a, b = rot_pt(r[0], r[1], rot), rot_pt(r[2], r[3], rot)
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))


class Body:
    """One part's things in its own coordinates (instance origin at 0, 0,
    unturned)."""

    def __init__(self, ref, items, bonds, x, y, rot, movable):
        self.ref, self.movable = ref, movable
        self.x, self.y, self.rot = float(x), float(y), int(rot) % 360
        inv = (360 - self.rot) % 360
        back = lambda p: rot_pt(p[0] - self.x, p[1] - self.y, inv)
        self.items = [(it, _turn((it.rect[0] - x, it.rect[1] - y, it.rect[2] - x, it.rect[3] - y), inv))
                      for it in items]
        self.bonds = [(back(a), back(b)) for a, b in bonds]
        self._cache = {}
        bx = [r for _it, r in self.items]
        self.box = (min(r[0] for r in bx), min(r[1] for r in bx),
                    max(r[2] for r in bx), max(r[3] for r in bx)) if bx else (0, 0, 0, 0)

    def pose(self):
        return (self.x, self.y, self.rot)

    def at(self, pose):
        """(items, bonds) in board coordinates at ``pose``."""
        x, y, rot = pose
        loc = self._cache.get(rot)
        if loc is None:
            loc = self._cache[rot] = ([(it, _turn(r, rot)) for it, r in self.items],
                                      [(rot_pt(*a, rot), rot_pt(*b, rot)) for a, b in self.bonds])
        its = [PR.Item((r[0] + x, r[1] + y, r[2] + x, r[3] + y), self.ref, it.net, it.kind,
                       it.tid, it.group, it.header) for it, r in loc[0]]
        return its, [((a[0] + x, a[1] + y), (b[0] + x, b[1] + y)) for a, b in loc[1]]


def _gap(a, b):
    return math.hypot(max(0.0, a[0] - b[2], b[0] - a[2]), max(0.0, a[1] - b[3], b[1] - a[3]))


class Board:
    """A design under a moving placement, always routed (coarse grid)."""
    #: um of track one pair of parts too close together is worth
    ILL = 40000.0

    def __init__(self, design, nofly, poses: Dict[str, tuple], movable, region,
                 cell=200.0, step=100.0, jumper_cost=8000.0, open_cost=60000.0, jumper_max=None):
        self.R = PR.Router(design, nofly, cell=cell, jumper_cost=jumper_cost,
                           jumper_max=jumper_max)
        self.region, self.step, self.open_cost = tuple(region), float(step), float(open_cost)
        self.bodies: Dict[str, Body] = {}
        self.fixed_items = []
        for o, (items, bonds) in self.R.by_owner.items():
            if o is None or o not in poses:
                self.fixed_items += items
                continue
            self.bodies[o] = Body(o, items, bonds, *poses[o], movable=o in movable)
        self.movable = sorted(o for o, b in self.bodies.items() if b.movable)
        self.world = {o: b.at(b.pose()) for o, b in self.bodies.items()}
        self.nets_of = {o: sorted({self.R.nid[it.net] for it, _r in b.items if it.tid})
                        for o, b in self.bodies.items()}
        self._bounds = {}
        self.fixed = (self.fixed_items, [])
        self.ill = {}
        self._ill_all()

    # ---- what may stand where -----------------------------------------------------------
    def _clash(self, wa, wb) -> float:
        """um by which two parts are too near each other (0 = fine)."""
        from .shape_router import _seg_rect_dist, _seg_seg_dist
        sp, bad = self.R.sp, 0.0
        (ia, ba), (ib, bb) = wa, wb
        A, B = self._bound(wa), self._bound(wb)
        if _gap(A, B) >= max(sp, self.R.gap):
            return 0.0
        for a in ia:
            if _gap(a.rect, B) >= sp:
                continue
            for b in ib:
                need = 0.0 if "fly" in (a.kind, b.kind) else sp
                ra, rb = a.rect, b.rect
                if ra[0] >= rb[2] + need or rb[0] >= ra[2] + need or \
                        ra[1] >= rb[3] + need or rb[1] >= ra[3] + need:
                    continue
                g = _gap(ra, rb)
                if g <= 0:                 # overlapping: by how much
                    g = -min(ra[2] - rb[0], rb[2] - ra[0], ra[3] - rb[1], rb[3] - ra[1])
                bad += max(0.0, need - g)
        for bonds, items in ((ba, ib), (bb, ia)):
            for p, q in bonds:
                for it in items:
                    if it.kind in ("body", "chip", "fly") and \
                            _seg_rect_dist(p[0], p[1], q[0], q[1], it.rect) <= 0:
                        bad += 500.0
        for p, q in ba:
            for r, s in bb:
                d = _seg_seg_dist(p[0], p[1], q[0], q[1], r[0], r[1], s[0], s[1])
                bad += max(0.0, self.R.gap - d)
        return bad

    def _bound(self, w):
        """The box round everything of a part (its items and bond wires)."""
        q = self._bounds.get(id(w))
        if q is None or q[0] is not w:
            rs = [i.rect for i in w[0]] + [(min(a[0], b[0]), min(a[1], b[1]),
                                            max(a[0], b[0]), max(a[1], b[1])) for a, b in w[1]]
            if len(self._bounds) > 4000:
                self._bounds.clear()
            q = self._bounds[id(w)] = (w, (min(r[0] for r in rs), min(r[1] for r in rs),
                                           max(r[2] for r in rs), max(r[3] for r in rs)))
        return q[1]

    def _out(self, w) -> float:
        x0, y0, x1, y1 = self.region
        return sum(max(0.0, x0 - i.rect[0]) + max(0.0, y0 - i.rect[1]) +
                   max(0.0, i.rect[2] - x1) + max(0.0, i.rect[3] - y1) for i in w[0])

    def _ill_all(self):
        self.ill = {}
        refs = sorted(self.world)
        for i, a in enumerate(refs):
            v = self._out(self.world[a]) + self._clash(self.world[a], self.fixed)
            if v:
                self.ill[(a,)] = v
            for b in refs[i + 1:]:
                v = self._clash(self.world[a], self.world[b])
                if v:
                    self.ill[(a, b)] = v

    def ill_with(self, new: Dict[str, tuple]) -> dict:
        """The violations the parts ``new`` (ref -> world) would have."""
        out = {}
        for a, wa in new.items():
            v = self._out(wa) + self._clash(wa, self.fixed)
            if v:
                out[(a,)] = v
            for b, wb in self.world.items():
                if b == a or (b in new and b < a):
                    continue
                v = self._clash(wa, new.get(b, wb))
                if v:
                    out[(a, b) if a < b else (b, a)] = v
        return out

    def fits(self, new: Dict[str, tuple]) -> bool:
        """May the parts ``new`` (ref -> pose) go there: no violation, or
        less of one than now."""
        was = sum(v for q, v in self.ill.items() if any(o in q for o in new))
        world = {o: self.bodies[o].at(p) for o, p in new.items()}
        if any(self._out(w) > was + 1e-6 for w in world.values()):
            return False
        return sum(self.ill_with(world).values()) <= was + 1e-6

    # ---- moving --------------------------------------------------------------------------
    def poses(self):
        return {o: b.pose() for o, b in self.bodies.items()}

    def _set(self, o, pose, world):
        b = self.bodies[o]
        b.x, b.y, b.rot = pose
        self.world[o] = world

    def set_poses(self, poses):
        """Put parts at ``poses`` and forget all routing."""
        R = self.R
        for k in list(R.routes):
            R.rip(k)
        R.hist[:] = 0
        R.ahist[:] = 0
        for o, p in poses.items():
            b = self.bodies.get(o)
            if b is None or b.pose() == tuple(p):
                continue
            R.lift(o)
            w = b.at(p)
            R.put(o, *w)
            self._set(o, tuple(p), w)
        self._ill_all()

    def cost(self) -> float:
        R = self.R
        c = R.score(self.open_cost)
        for k in R.routes:
            b, jb = R.clash(k)
            if len(b) or len(jb):
                # shared by both nets: half each; a long overlap is worse
                c += 0.35 * self.open_cost + R.cell * 4.0 * (len(b) + len(jb))
        return c + sum(self.ILL + 20.0 * v for v in self.ill.values())

    def route_all(self, rounds=16):
        self.R.negotiate(rounds=rounds, patience=4)
        return self.cost()

    def wire(self, ks, world=None) -> float:
        """Straight-line length of nets ``ks`` (MST over the pads), with
        the parts in ``world`` moved."""
        world = world or {}
        pts: Dict[int, dict] = {k: {} for k in ks}
        for its in [self.fixed_items] + [(world.get(o) or w)[0] for o, w in self.world.items()]:
            for it in its:
                if it.tid:
                    k = self.R.nid[it.net]
                    if k in pts:
                        pts[k].setdefault(it.group, ((it.rect[0] + it.rect[2]) / 2.0,
                                                     (it.rect[1] + it.rect[3]) / 2.0))
        return sum(mst(list(p.values()))[0] for p in pts.values())

    def try_move(self, new: Dict[str, tuple], old_cost: float, T: float, rng) -> Optional[float]:
        """Move parts to ``new`` (ref -> pose), re-route what that disturbs;
        keep it by the Metropolis rule at ``T``. -> the new cost, or None
        (undone)."""
        R = self.R
        world = {o: self.bodies[o].at(p) for o, p in new.items()}
        ill = self.ill_with(world)
        was = {q: v for q, v in self.ill.items() if any(o in q for o in new)}
        if sum(ill.values()) > sum(was.values()) + 1e-6:
            return None
        ks = sorted({k for o in new for k in self.nets_of[o]})
        # cheap look first: far longer straight lines never route shorter
        dw = self.wire(ks, world) - self.wire(ks)
        if dw > 4.0 * T + 4000.0:
            return None
        old = {o: (self.bodies[o].pose(), self.world[o]) for o in new}
        snap, hist, ahist = R.snapshot(), R.hist.copy(), R.ahist.copy()
        old_ill = dict(self.ill)
        for k in ks:
            R.rip(k)
        for o in new:
            R.lift(o)
        for o, p in new.items():
            R.put(o, *world[o])
            self._set(o, tuple(p), world[o])
        for q in was:
            del self.ill[q]
        self.ill.update(ill)
        dirty = set(ks) | {k for k in range(len(R.nets)) if k not in ks and R.stale(k)}
        # nets in trouble elsewhere wait, but for one move in six
        ill_nets = {k for k in R.routes if k not in dirty and
                    (R.routes[k].open or any(len(v) for v in R.clash(k)))}
        leave = ()
        if rng.random() < 1 / 6.0:
            dirty |= ill_nets
        else:
            leave = ill_nets
        for k in dirty:
            R.rip(k)
        R.hist *= 0.5
        R.ahist *= 0.5
        R.negotiate(dirty=dirty, rounds=6, pf=2.0, patience=2, leave=leave)
        c = self.cost()
        d = c - old_cost
        if d <= 0 or (T > 0 and rng.random() < math.exp(-d / T)):
            return c
        for o in new:
            R.lift(o)
        for o, (p, w) in old.items():
            R.put(o, *w)
            self._set(o, p, w)
        self.ill = old_ill
        R.restore(snap)
        R.hist[:], R.ahist[:] = hist, ahist
        return None

    # ---- moves ---------------------------------------------------------------------------------
    def snap(self, x, y):
        s = self.step
        return round(x / s) * s, round(y / s) * s

    def _centre(self, o, pose=None):
        b = self.bodies[o]
        x, y, rot = pose or b.pose()
        q = _turn(b.box, rot)
        return x + (q[0] + q[2]) / 2.0, y + (q[1] + q[3]) / 2.0

    def _centred(self, o, cx, cy, rot):
        """The pose that puts part o's middle at (cx, cy)."""
        q = _turn(self.bodies[o].box, rot)
        x, y = self.snap(cx - (q[0] + q[2]) / 2.0, cy - (q[1] + q[3]) / 2.0)
        # on the part's own grid phase: its start may be off the step
        return (x, y, rot)

    def pull(self, o):
        """Where part o's nets want it: the median of the pads they reach."""
        xs, ys = [], []
        mine = set(self.nets_of[o])
        for q, (its, _b) in list(self.world.items()) + [(None, (self.fixed_items, []))]:
            if q == o:
                continue
            for it in its:
                if it.tid and self.R.nid[it.net] in mine:
                    xs.append((it.rect[0] + it.rect[2]) / 2.0)
                    ys.append((it.rect[1] + it.rect[3]) / 2.0)
        return (float(np.median(xs)), float(np.median(ys))) if xs else self._centre(o)

    def trouble(self) -> Dict[str, float]:
        """How much each movable part's nets cost now -- what to move."""
        R = self.R
        w = {}
        for k, rt in R.routes.items():
            b, jb = R.clash(k)
            w[k] = 8.0 * len(rt.open) + 1.5 * len(rt.jumps) + (4.0 if len(b) or len(jb) else 0.0)
        out = {}
        for o in self.movable:
            out[o] = 1.0 + sum(w.get(k, 0.0) for k in self.nets_of[o])
            if any(o in q for q in self.ill):
                out[o] += 12.0
        return out

    def propose(self, rng, sigma, weights) -> Optional[Dict[str, tuple]]:
        refs = list(weights)
        o = rng.choices(refs, [weights[r] for r in refs])[0]
        b = self.bodies[o]
        u = rng.random()
        cx, cy = self._centre(o)
        if u < 0.45:
            dx, dy = rng.gauss(0, sigma), rng.gauss(0, sigma)
            if rng.random() < 0.4:
                dx, dy = (dx, 0.0) if rng.random() < 0.5 else (0.0, dy)
            p = (*self.snap(b.x + dx, b.y + dy), b.rot)
        elif u < 0.70:
            p = self._centred(o, cx + rng.gauss(0, sigma / 4), cy + rng.gauss(0, sigma / 4),
                              (b.rot + rng.choice((90, 180, 270))) % 360)
        elif u < 0.82:
            px, py = self.pull(o)
            f = rng.uniform(0.2, 1.0)
            p = self._centred(o, cx + (px - cx) * f + rng.gauss(0, sigma / 2),
                              cy + (py - cy) * f + rng.gauss(0, sigma / 2),
                              (b.rot + rng.choice((0, 0, 90, 180, 270))) % 360)
        else:
            near = sorted((q for q in self.movable if q != o),
                          key=lambda q: math.dist(self._centre(q), (cx, cy)))
            if not near:
                return None
            q = near[min(len(near) - 1, int(rng.expovariate(1 / 4.0)))]
            qx, qy = self._centre(q)
            return {o: self._centred(o, qx, qy, (b.rot + rng.choice((0, 0, 90, 180, 270))) % 360),
                    q: self._centred(q, cx, cy, (self.bodies[q].rot +
                                                 rng.choice((0, 0, 90, 180, 270))) % 360)}
        return None if p == b.pose() else {o: p}

    def anneal(self, seconds: float, seed: int = 0, T0: float = 9000.0, T1: float = 250.0,
               on_line=None, cancel=None, tag: str = "") -> dict:
        """Move parts for ``seconds``, the routing live. Leaves the best
        placement set and routed. -> {"cost", "poses", "routes", "tried", "kept"}."""
        say = on_line or (lambda _m: None)
        rng = random.Random(seed)
        cur = self.cost()
        best = (cur, self.poses(), dict(self.R.routes))
        t0 = last = time.time()
        tried = kept = 0
        wide = 0.25 * max(self.region[2] - self.region[0], self.region[3] - self.region[1])
        weights = self.trouble()
        while self.movable:
            f = (time.time() - t0) / max(seconds, 1e-6)
            if f >= 1.0 or (cancel and cancel()):
                break
            T = T0 * (T1 / T0) ** f
            sigma = wide * (1.0 - f) ** 2 + self.step
            mv = None
            for _q in range(40):                   # look for one that fits, before routing it
                mv = self.propose(rng, sigma, weights)
                if mv and self.fits(mv):
                    break
                mv = None
            if not mv:
                continue
            tried += 1
            c = self.try_move(mv, cur, T, rng)
            if c is not None:
                kept += 1
                cur = c
                weights = self.trouble()
                if cur < best[0] - 1.0:
                    best = (cur, self.poses(), dict(self.R.routes))
            if time.time() - last > max(10.0, seconds / 12.0):
                last = time.time()
                say(f"{tag}{100 * f:3.0f}%  cost {cur / 1000:.0f} (best {best[0] / 1000:.0f})  "
                    f"{self.status()}  {tried} moves tried, {kept} kept")
        self.set_poses(best[1])
        self.set_routes(best[2])
        return {"cost": best[0], "poses": best[1], "routes": best[2], "tried": tried, "kept": kept}

    def set_routes(self, routes):
        for k in list(self.R.routes):
            self.R.rip(k)
        for k, r in routes.items():
            self.R.routes[k] = r
            self.R._finish(k)

    def status(self) -> str:
        R = self.R
        bad = sum(1 for k in R.routes if any(len(v) for v in R.clash(k)))
        return (f"{R.connections()} connections: {R.open_count()} with no way, {bad} net(s) "
                f"overlapping, {R.jumper_count()} jumper(s), {R.length() / 1000:.0f} mm")


# ---- one worker (its own process when there are several) -----------------------------------------

_LINES = _HALT = None        # in a worker: where its progress goes, and Stop


def _worker(lines, halt):
    global _LINES, _HALT
    _LINES, _HALT = lines, halt


def _work(job, on_line=None, cancel=None):
    on_line = on_line or (_LINES.put if _LINES is not None else None)
    cancel = cancel or (_HALT.is_set if _HALT is not None else None)
    b = Board(**job["board"])
    b.set_poses(job["start"])
    c0 = b.route_all()
    r = b.anneal(job["seconds"], seed=job["seed"], on_line=on_line, cancel=cancel, tag=job["tag"])
    r.update(name=job["tag"].strip(": "), before=c0, status=b.status())
    return r


# ---- with a design ------------------------------------------------------------------------------------

def _template(session, name, S):
    """The Board arguments of the design as it stands."""
    from . import hybridroute as H
    from .autoplace_session import _region, load_settings
    d, m = H.export_design(session, name, layers=1, keep_existing=False)
    ox, oy = m["origin"]
    cell = session.library.get_cell(name)
    nofly = [(r, (b[0] - ox, b[1] - oy, b[2] - ox, b[3] - oy)) for r, b in m.get("nofly") or []]
    poses = {r.label: (r.origin[0] - ox, r.origin[1] - oy, int(round(r.rotation)) % 360)
             for r in cell.srefs if r.label}
    A = load_settings(session.library)
    rg = _region(session, cell, float(A["edge"]))
    region = (rg[0] - ox, rg[1] - oy, rg[2] - ox, rg[3] - oy)
    step = float(S["step"] or 0) or float(A["grid"]) or 50.0
    return d, m, nofly, poses, region, step


def _unbonded(session, name) -> bool:
    from . import hybridroute as H
    try:
        _d, m = H.export_design(session, name, layers=1, keep_existing=False)
        return bool(m.get("unbonded"))
    except LayoutError:
        return False


def prepare(session, netlist=None, cell_name: Optional[str] = None, only=None,
            jumper_max: Optional[float] = None, on_line=None, cancel=None, **settings) -> dict:
    """The job solve() works on, read from the design: parts still missing
    are put down by Auto Place, unbonded dies fanned out (both drawn)."""
    from .autoplace_session import build_job
    unknown = set(settings) - set(DEFAULTS)
    if unknown:
        raise LayoutError(f"Place and Route has no setting {', '.join(sorted(unknown))} "
                          f"(it has {', '.join(DEFAULTS)})")
    S = dict(DEFAULTS, **{k: v for k, v in settings.items() if v is not None})
    say = on_line or (lambda _m: None)
    name = cell_name or session.current_cell_name
    if name not in session.library.cells:
        raise LayoutError("no current cell")
    if S["fresh"] and netlist is None:
        raise LayoutError("a fresh start needs the netlist")
    have = {r.label for r in session.library.get_cell(name).srefs if r.label}
    if netlist is not None:
        placer, _info = build_job(session, netlist, cell_name=name)
        missing = [p.ref for p in placer.parts if p.ref not in have]
        if missing:
            say(f"{len(missing)} part(s) not on the board yet: Auto Place puts them down")
            session.auto_place(netlist, cell_name=name, cancel=cancel)
    if _unbonded(session, name):
        say("fanning out the die bonds")
        session.fan_out_die_bonds(cell_name=name)
    d, m, nofly, poses, region, step = _template(session, name, S)
    locked = set(session.locked_parts(name))
    movable = {r for r in poses if r not in locked and (only is None or r in set(only))}
    placers = []
    if netlist is not None and only is None:
        for k in range(int(S["seeds"])):
            placer, info = build_job(session, netlist, cell_name=name,
                                     settings={"seed": int(S["seed"]) + k, "tries": 1})
            movable &= {placer.parts[i].ref for i in placer.movable}
            placers.append((int(S["seed"]) + k, placer, float(info["settings"]["effort"])))
    return {"name": name, "S": S, "design": d, "nofly": nofly, "origin": m["origin"],
            "poses": poses, "movable": movable, "placers": placers, "jumper_max": jumper_max,
            "board": dict(design=d, nofly=nofly, poses=poses, movable=movable, region=region,
                          cell=float(S["coarse"]), step=step, jumper_cost=float(S["jumper_cost"]),
                          open_cost=float(S["open_cost"]), jumper_max=jumper_max)}


def solve(job: dict, on_line=None, cancel=None) -> dict:
    """Place and route ``job`` -- no design touched, so it may run on a
    thread of its own. -> {"poses" (cell coordinates), "router" (the fine
    route), "place" (see place_and_route())}."""
    S, poses, board = job["S"], job["poses"], job["board"]
    say = on_line or (lambda _m: None)
    stop = cancel or (lambda: False)
    ox, oy = job["origin"]
    B = Board(**board)
    if not B.movable:
        raise LayoutError("no part may move: every part is locked (or has nothing to route)")
    ranked = []

    def start(nm, q):
        B.set_poses(q)
        c = B.route_all()
        ranked.append((c, nm, q, dict(B.R.routes)))
        say(f"start {nm}: cost {c / 1000:.0f}  {B.status()}")
    start("as placed", poses)
    for sd, placer, effort in job["placers"]:
        if stop():
            break
        placer.run(effort=effort, cancel=cancel)
        q = dict(poses)
        q.update({p.ref: (p.x - ox, p.y - oy, int(p.rot) % 360) for p in placer.parts
                  if p.ref in poses and p.ref in job["movable"]})
        start(f"Auto Place seed {sd}", q)
    if S["fresh"] and len(ranked) > 1:
        ranked = ranked[1:]
    ranked.sort(key=lambda z: z[0])
    # a start far behind the best is not worth a worker: the best goes again
    # with other random numbers
    good = [r for r in ranked if r[0] <= 1.3 * ranked[0][0]]
    nw = max(1, min(int(S["workers"]), 32))
    sec = 60.0 * float(S["minutes"])
    jobs = [{"board": board, "start": good[i % len(good)][2], "seconds": sec,
             "seed": int(S["seed"]) + 101 * i, "tag": f"{i + 1} ({good[i % len(good)][1]}): "}
            for i in range(nw)]
    results = []
    if sec > 0 and not stop():
        if nw == 1:
            results = [_work(jobs[0], on_line=say, cancel=stop)]
        else:
            import multiprocessing as mp
            say(f"{nw} workers, {S['minutes']:g} min each side by side")
            ctx = mp.get_context("spawn")
            lines, halt = ctx.Queue(), ctx.Event()
            with ctx.Pool(nw, initializer=_worker, initargs=(lines, halt)) as pool:
                left = [pool.apply_async(_work, (j,)) for j in jobs]
                while left:
                    if stop():
                        halt.set()                 # each hands in its best so far
                    while not lines.empty():
                        say(lines.get())
                    for a in [a for a in left if a.ready()]:
                        left.remove(a)
                        results.append(a.get())
                        say(f"{results[-1]['name']}: cost {results[-1]['before'] / 1000:.0f} -> "
                            f"{results[-1]['cost'] / 1000:.0f}  {results[-1]['status']}")
                    time.sleep(0.2)
    cands = [(r["cost"], r["name"], r["poses"], r["routes"]) for r in results] + ranked
    cands.sort(key=lambda z: z[0])
    # the fine grid chooses among the best
    best, seen = None, []
    for c, nm, q, routes in cands[:max(2, min(4, nw))]:
        if q in seen:
            continue
        seen.append(q)
        B.set_poses(q)
        for how in ("carried over", "from nothing"):
            F = PR.Router(job["design"], job["nofly"], cell=float(S["fine"]),
                          jumper_cost=float(S["jumper_cost"]), jumper_max=job["jumper_max"])
            for o, w in B.world.items():
                F.lift(o)
                F.put(o, *w)
            if how == "carried over":
                B.set_routes(routes)
                F.adopt(B.R)
                F.complete()
            else:
                F.negotiate(rounds=40, patience=12)
                F.settle()
                F.polish()
            key = (F.open_count() + len(B.ill), F.score())
            say(f"fine route of {nm}, {how}: {F.connections() - F.open_count()}/{F.connections()} "
                f"routed, {F.jumper_count()} jumper(s), {F.length() / 1000:.0f} mm"
                + (f", {len(B.ill)} pair(s) of parts too close" if B.ill else ""))
            if best is None or key < best[0]:
                best = (key, nm, q, [list(k) + [round(v)] for k, v in B.ill.items()], F)
    _key, nm, q, illegal, F = best
    if illegal:
        say("still too close together: " + ", ".join(" / ".join(map(str, v[:-1])) + f" ({v[-1]} um)"
                                                     for v in illegal))
    return {"router": F, "poses": {o: (q[o][0] + ox, q[o][1] + oy, q[o][2]) for o in B.movable},
            "place": {"start": nm, "tried": sum(r["tried"] for r in results),
                      "kept": sum(r["kept"] for r in results), "workers": nw, "illegal": illegal,
                      "moved": sorted(o for o in B.movable if tuple(q[o]) != tuple(poses[o]))}}


def draw(session, job: dict, sol: dict, on_line=None) -> dict:
    """Put solve()'s placement and routing into the cell. The routing is
    checked against the cell as drawn: exported again, routes that no longer
    fit there laid again."""
    from . import hybridroute as H
    name, S = job["name"], job["S"]
    write_poses(session, name, sol["poses"])
    d, m, nofly, *_ = _template(session, name, S)
    routed = PR.route(d, nofly, cell=float(S["fine"]), jumper_cost=float(S["jumper_cost"]),
                      jumper_max=job["jumper_max"], on_line=on_line, start=sol["router"])
    st = H.apply_routed(session, routed, m, remove_existing=True)
    st.update(engine="planar", layers=1, unbonded=m.get("unbonded") or [], place=sol["place"])
    return st


def place_and_route(session, netlist=None, cell_name: Optional[str] = None, on_line=None,
                    cancel=None, only=None, jumper_max: Optional[float] = None, **settings) -> dict:
    """See the module doc. ``netlist`` (a KiCad .net / CSV path or a parsed
    one) places parts that are not on the board yet and gives the Auto Place
    starts; without it the placement on the board is worked on. ``only``: the
    refs allowed to move. ``settings``: see DEFAULTS. Undo steps: the old
    tracks out, the placement, the routing. -> the router's result as
    hybrid_route() returns it, plus "place" {"start", "moved", "tried",
    "kept", "workers", "seconds", "illegal"}."""
    t0 = time.time()
    job = prepare(session, netlist, cell_name=cell_name, only=only, jumper_max=jumper_max,
                  on_line=on_line, cancel=cancel, **settings)
    sol = solve(job, on_line=on_line, cancel=cancel)
    st = draw(session, job, sol, on_line=on_line)
    st["place"]["seconds"] = round(time.time() - t0)
    return st


def write_poses(session, name, poses):
    """Move the instances to ``poses`` {ref: (x, y, rot)} (cell coordinates),
    the dies' bonds and fingers with them; the old tracks come out first.
    One undo step."""
    from .autoplace_session import _xf
    from .fanout import carry_bonds
    session.unroute(cell_name=name)
    cell = session.library.get_cell(name)
    session.checkpoint()
    with session._batch():
        moved = {}
        for r in cell.srefs:
            if r.label in poses:
                x, y, rot = poses[r.label]
                f = _xf(r)
                r.origin = (int(round(x)), int(round(y)))
                r.rotation = float(rot)
                moved[r.label] = (f, _xf(r), r.cell_name)
        carry_bonds(session, name, moved)
    session._notify()


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m hlayout.scripting.place_route",
                                 description="Place and route a chip-and-wire hybrid on one conductor.")
    ap.add_argument("gds", help="the design (.gds with its .hlaux beside it)")
    ap.add_argument("--netlist", help="KiCad .net (or CSV) -- omit to improve the placement on the board")
    ap.add_argument("--out", help="write here (default: <design>_placed_routed.gds)")
    ap.add_argument("--minutes", type=float)
    ap.add_argument("--workers", type=int, help="processes side by side")
    ap.add_argument("--seeds", type=int, help="Auto Place starts to try")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--fresh", action="store_true", help="ignore the placement on the board")
    ap.add_argument("--jumper-cost", type=float, help="um of track one jumper is worth")
    ap.add_argument("--jumper-max", type=float, help="longest jumper, um")
    a = ap.parse_args(argv)
    from .api import Session
    out = a.out or os.path.splitext(a.gds)[0] + "_placed_routed.gds"
    if os.path.abspath(out) == os.path.abspath(a.gds):
        ap.error("--out is the design itself: give it another name")
    s = Session.open_design(a.gds)
    r = place_and_route(s, a.netlist, on_line=lambda m: print(m, flush=True), minutes=a.minutes,
                        workers=a.workers, seeds=a.seeds, seed=a.seed, fresh=a.fresh, jumper_cost=a.jumper_cost,
                        jumper_max=a.jumper_max)
    s.save_design(out)
    st = r["stats"]
    print(f"{st['routed']}/{st['connections']} routed, {r['jumpers']} jumper(s) -> {out}")
    for u in r["unrouted"]:
        print(f"  open: {u['net']}  {u['from']} -> {u['to']}")
    return 0 if not r["unrouted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

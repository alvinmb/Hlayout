# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Planar router: one conductor, wire-bond jumpers, negotiated congestion.

PathFinder (hlayout.scripting.pathfinder) negotiates -- every net shares
space at first, at a rising price -- but its only crossing is a printed
COND2 bridge. The Shape engine lays wire-bond jumpers, but routes net after
net, so the early nets wall the late ones in. This router does both: a
jumper is an edge of the same graph the tracks run on, so every connection
weighs "round" against "over" each time it is routed, and jumpers move,
appear and go as the nets settle.

The graph: a uniform grid (``cell`` um) in two planes, H and V (a change of
plane is a bend), plus jumper edges along both axes in a few lengths from
the bond rules' minimum to their maximum. Shortest paths are an A* compiled
by Numba where that is installed (hlayout.scripting.planar_kernel), else
SciPy's Dijkstra: slower, same rules, nothing to build on Windows.

Rules kept (as the other engines keep them):
  * track to foreign copper, printed ink, dies: the conductor spacing,
    measured from the track's square, not its centre; a chip part's ceramic
    is not copper, a track only stays out from under it (not even that with
    "Allow tracks under chip parts"); the substrate edge clearance;
  * a jumper: length within the bond rules, never over a part or a die,
    never within the spacing of another bond wire (die bonds included), its
    lands spaced like copper, the spacing off every die -- also on the die's
    own attach pad -- and never on a header pad;
  * the grid does not decide what fits: where a pad's way out is so tight that
    only its own centre line keeps the spacing (bond fingers a track and a
    space apart), the cells of that line are judged on the line itself, not
    on the grid beside it, and the track is drawn there ("tight" cells);
  * a track leaves a pad inside the pad's own width -- no landing on a
    corner -- and is lined up on the pad's centre line afterwards.

Whatever still overlaps when the rounds run out is taken off and reported
unrouted: the result never holds a short.

Router keeps all of its maps per part, so a part can be moved and only the
nets it disturbs routed again: hlayout.scripting.place_route does that
thousands of times. route() is the plain one-shot engine: same design dict
in, same result dict out as the other engines (apply_routed draws it).
"""
import copy
import math
import time
from typing import Dict, List, Optional

import numpy as np

from . import planar_kernel as KN
from . import shape_router as SR

INF = float("inf")
#: negotiation: first present-congestion factor, growth per round, cap, history
PF0, PF_GROW, PF_MAX, HIST = 1.0, 1.6, 60.0, 0.6
#: um of track one bend is worth, in track widths
BEND = 1.5


def is_net(n) -> bool:
    return bool(n) and not n.startswith("~") and not n.lower().startswith("unconnected")


def owner_of(pid: str, dies, role: str = "") -> Optional[str]:
    """The die a substrate pad belongs to (its bond finger F_U1_7, its attach
    pad Q1_3), or None: a header / free pad, which never moves."""
    if role == "BOND_FINGER" and pid.startswith("F_"):
        ref = pid[2:].rsplit("_", 1)[0]
        return ref if ref in dies else None
    for ref in dies:
        if pid.startswith(ref + "_"):
            return ref
    return None


class Item:
    """One fixed thing on the board: ``rect`` (um, substrate), the ``owner``
    part (None = never moves), ``net`` (copper) or None, and ``kind``:
    pad | body (needs the spacing) | chip (ceramic: no spacing) | fly
    (jumpers only: a part's no-fly box). ``header``: an I/O pad, which its
    own bond to the package needs (no jumper lands on it)."""
    __slots__ = ("rect", "owner", "net", "kind", "tid", "group", "header")

    def __init__(self, rect, owner, net, kind, tid=None, group=None, header=False):
        self.rect, self.owner, self.net, self.kind = tuple(map(float, rect)), owner, net, kind
        self.tid, self.group, self.header = tid, group, header


def items_of(design: dict, nofly=()) -> tuple:
    """(items, bonds) of a hybrid.json design. ``nofly``: [(ref, box)] in
    substrate coordinates, boxes no jumper may cross besides the parts' own.
    ``bonds``: [(owner, (x, y), (x, y))] -- the die bonds already there."""
    P = SR.ShapeProblem(design)
    dies = {d["refdes"]: d for d in design.get("dies") or []}
    comps = {c["refdes"]: c for c in design.get("components") or []}
    group = {}
    for net, gs in P.groups.items():
        for k, g in enumerate(gs):
            for t in g:
                group[t.tid] = (net, g[0].tid)
    out = []
    sp = P.min_space
    pads = design.get("substratePads") or []
    for d in dies.values():
        r = SR._die_rect(d)
        k = max(0.0, float(d.get("attachKeepoutUm", 0) or 0) - sp)
        under = {p.get("net") for p in pads if p.get("net") and SR._overlap(SR._rect_of_pad(p), r)}
        own = under.pop() if len(under) == 1 else None
        out.append(Item((r[0] - k, r[1] - k, r[2] + k, r[3] + k), d["refdes"], own, "body"))
        out.append(Item(r, d["refdes"], None, "fly"))
    for p in pads:
        pid = str(p["id"])
        g = group.get(pid)
        who = owner_of(pid, dies, p.get("role", ""))
        out.append(Item(SR._rect_of_pad(p), who, p.get("net") or "~" + pid, "pad",
                        pid if g else None, g and g[1], header=who is None and pid.startswith("IO")))
    for ref, c in comps.items():
        if P.layers[0] in (c.get("obstacleLayers") or []):
            out.append(Item(SR._comp_body_rect(c), ref, None,
                            "chip" if c.get("kind") == "CHIP" else "body"))
        out.append(Item(SR._comp_keepoff_rect(c), ref, None, "fly"))
        for key, nm in (("pinA", "A"), ("pinB", "B")):
            if c.get(key):
                tid = f"{ref}.{nm}"
                g = group.get(tid)
                out.append(Item(SR._comp_pin_rect(c, c[key]), ref, c[key].get("net") or "~" + tid,
                                "pad", tid if g else None, g and g[1]))
    for ref, b in nofly or ():
        out.append(Item(b, ref if ref in dies or ref in comps else None, None, "fly"))
    rt = design.get("routing") or {}
    for r in (rt.get("keepouts") or {}).get(P.layers[0]) or []:
        if len(r) == 4:
            out.append(Item(r, None, None, "body"))
    for ft in rt.get("fixedTraces") or []:
        if ft.get("layer") != P.layers[0]:
            continue
        hw = float(ft.get("widthUm", P.min_line)) / 2.0
        pts = [SR._pt(q) for q in ft.get("points") or []]
        for a, b in zip(pts, pts[1:]):
            out.append(Item((min(a[0], b[0]) - hw, min(a[1], b[1]) - hw,
                             max(a[0], b[0]) + hw, max(a[1], b[1]) + hw),
                            None, ft.get("net") or "~fixed", "pad"))
    padpos = {str(p["id"]): SR._pt(p["position"]) for p in pads}
    bonds = []
    for w in design.get("wires") or []:
        ends, who = [], None
        for e in (w.get("from") or {}, w.get("to") or {}):
            if e.get("kind") == "DIE_PAD":
                d = dies.get(e.get("die"))
                q = next((q for q in (d or {}).get("pads") or []
                          if str(q.get("id")) == str(e.get("pad"))), None)
                if q is None:
                    continue
                o, v = SR._pt(d["origin"]), SR._pt(q["position"])
                ends.append((o[0] + v[0], o[1] + v[1]))
                who = d["refdes"]
            elif str(e.get("pad")) in padpos:
                ends.append(padpos[str(e.get("pad"))])
        if len(ends) == 2 and ends[0] != ends[1]:
            bonds.append((who, ends[0], ends[1]))
    return out, bonds, P


class NetRoute:
    """What routing one net put on the board. ``conns``: one dict per
    connection made: path [(cell, plane)], jumps [(cell a, cell b)], to."""
    __slots__ = ("conns", "open", "cells", "jumps", "halo", "air", "length", "tight", "pos")

    def __init__(self):
        self.conns, self.open = [], []
        self.cells = np.empty(0, np.int64)
        self.jumps = []
        self.halo = None              # per width class: cells this copper keeps others off
        self.air = np.empty(0, np.int64)
        self.length = 0.0
        self.tight = {}               # cell -> (x, y, axes): drawn off the grid, there
        self.pos = np.empty((0, 2))   # where each of ``cells`` really is


class Router:
    def __init__(self, design: dict, nofly=(), cell: float = 100.0,
                 jumper_cost: float = 8000.0, jumper_max: Optional[float] = None,
                 jumpers: Optional[bool] = None, jump_steps: int = 4,
                 compiled: Optional[bool] = None):
        items, bonds, P = items_of(design, nofly)
        self.P, self.design = P, design
        self.cell = float(cell)
        self.sp = P.min_space
        self.w, self.h, self.edge = P.w, P.h, P.edge
        c = self.cell
        # grid lines on the multiples of the cell: parts placed on a grid the
        # cell divides then have their pads' centres on it
        self.nx = int(math.floor((self.w - 1e-6) / c))
        self.ny = int(math.floor((self.h - 1e-6) / c))
        self.n = self.nx * self.ny
        self.xs = (np.arange(self.nx) + 1) * c
        self.ys = (np.arange(self.ny) + 1) * c
        self.nets = sorted({it.net for it in items if it.tid})
        self.nid = {n: k for k, n in enumerate(self.nets)}
        self.land = P.land
        # a land wider than the net's track: the net claims the land's width all along
        self.width = {n: P.width_of(n) for n in self.nets}
        self.claim = {n: max(self.width[n], self.land) for n in self.nets}
        self.classes = sorted(set(self.claim.values())) or [P.min_line]
        self.cls = [self.classes.index(self.claim[n]) for n in self.nets]
        nc, n = len(self.classes), self.n
        self.jumpers = P.jumpers_allowed if jumpers is None else bool(jumpers)
        self.jcost = float(jumper_cost)
        self.jmin = max(P.jmin, self.land + self.sp)
        self.jmax = min(P.jmax, float(jumper_max)) if jumper_max else P.jmax
        self.gap = max(self.sp, 50.0)
        self.bend = BEND * P.min_line
        # fixed things, counted per cell so that taking a part off is exact
        self.hard = np.zeros((nc, n), np.int32)        # no net may use the cell
        self.pads = np.zeros((nc, n), np.int32)        # too near this many netted pads
        self.own = {}                                  # (class, net) -> own pads' share
        self.fly = np.zeros(n, np.int32)               # no jumper may pass here
        for k, wd in enumerate(self.classes):
            e = self.edge + wd / 2.0
            X, Y = np.meshgrid(self.xs, self.ys)
            self.hard[k] += ((X < e) | (X > self.w - e) | (Y < e) | (Y > self.h - e)).ravel()
        self.noland = np.zeros(n, np.int32)            # no jumper may land here
        self._nl = self.noland                         # ... for the net being routed
        # routed copper
        self.occ = np.zeros((nc, n), np.int32)
        self.air = np.zeros(n, np.int32)
        self.hist = np.zeros(n)
        self.ahist = np.zeros(n)
        self.routes: Dict[int, NetRoute] = {}
        self._kern = {}
        self.compiled = KN.AVAILABLE if compiled is None else bool(compiled)
        self.lo = int(math.ceil(self.jmin / c - 1e-9))
        self.hi = int(math.floor(self.jmax / c + 1e-9)) if self.jumpers else -1
        if self.compiled:
            self._dist, self._pred = np.zeros(2 * n), np.zeros(2 * n, np.int64)
            self._seen, self._tick = np.zeros(2 * n, np.int64), 0
            self._hk, self._hv = np.zeros(16 * n + 4096), np.zeros(16 * n + 4096, np.int64)
        else:
            self._graph(jump_steps)
        self._fixed, self._ways = None, {}
        self.by_owner: Dict[Optional[str], tuple] = {}
        for it in items:
            self.by_owner.setdefault(it.owner, ([], []))[0].append(it)
        for who, a, b in bonds:
            self.by_owner.setdefault(who, ([], []))[1].append((a, b))
        self.terms: Dict[int, Dict[str, list]] = {k: {} for k in range(len(self.nets))}
        self.on = {}
        for o in list(self.by_owner):
            self.put(o)

    # ---- geometry -> cells ------------------------------------------------------------
    def _window(self, r, g):
        c = self.cell
        i0 = max(0, int(math.ceil((r[0] - g) / c - 1e-9)) - 1)
        i1 = min(self.nx, int(math.floor((r[2] + g) / c + 1e-9)))
        j0 = max(0, int(math.ceil((r[1] - g) / c - 1e-9)) - 1)
        j1 = min(self.ny, int(math.floor((r[3] + g) / c + 1e-9)))
        return i0, i1, j0, j1

    def near(self, r, hw, sp) -> np.ndarray:
        """Cells where a square of half-side ``hw`` comes within ``sp`` of rect
        ``r`` (sp <= 0: overlaps it)."""
        g = hw + max(sp, 0.0)
        i0, i1, j0, j1 = self._window(r, g)
        if i0 >= i1 or j0 >= j1:
            return np.empty(0, np.int64)
        x, y = self.xs[i0:i1], self.ys[j0:j1]
        dx = np.maximum(0.0, np.maximum(r[0] - x, x - r[2]) - hw)
        dy = np.maximum(0.0, np.maximum(r[1] - y, y - r[3]) - hw)
        if sp > 0:
            m = (dx[None, :] ** 2 + dy[:, None] ** 2) < sp * sp - 1e-6
        else:
            mx = np.maximum(r[0] - x, x - r[2]) < hw - 1e-6
            my = np.maximum(r[1] - y, y - r[3]) < hw - 1e-6
            m = mx[None, :] & my[:, None]
        jj, ii = np.nonzero(m)
        return (jj + j0) * self.nx + ii + i0

    def line_cells(self, a, b, g) -> np.ndarray:
        """Cells whose centre lies within ``g`` of segment a-b."""
        r = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
        i0, i1, j0, j1 = self._window(r, g)
        if i0 >= i1 or j0 >= j1:
            return np.empty(0, np.int64)
        X, Y = np.meshgrid(self.xs[i0:i1], self.ys[j0:j1])
        dx, dy = b[0] - a[0], b[1] - a[1]
        L2 = dx * dx + dy * dy or 1.0
        t = np.clip(((X - a[0]) * dx + (Y - a[1]) * dy) / L2, 0.0, 1.0)
        m = np.hypot(X - a[0] - t * dx, Y - a[1] - t * dy) < g - 1e-6
        jj, ii = np.nonzero(m)
        return (jj + j0) * self.nx + ii + i0

    def xy(self, k):
        return float(self.xs[k % self.nx]), float(self.ys[k // self.nx])

    # ---- parts on and off the board -----------------------------------------------------
    def _stamp(self, items, bonds):
        """The cells ``items`` / ``bonds`` block: ("hard"|"pads", class, net,
        cells) and no-fly cells, plus the terminals."""
        st, fly, terms, noland = [], [], [], []
        hl = self.land / 2.0
        for it in items:
            if it.kind != "pad" or it.header:
                noland.append(self.near(it.rect, hl, self.sp if it.kind == "body" else 0.0))
            if it.kind == "fly":
                fly.append(self.near(it.rect, 1.0, 0.0))
                continue
            k = self.nid.get(it.net)
            for c, wd in enumerate(self.classes):
                sp = 0.0 if it.kind == "chip" else self.sp
                # a pad narrower than its own track: that track sticks out of it
                g = 0.0
                if it.kind == "pad" and k is not None:
                    side = min(it.rect[2] - it.rect[0], it.rect[3] - it.rect[1])
                    g = max(0.0, (self.width[it.net] - side) / 2.0)
                r = it.rect if not g else (it.rect[0] - g, it.rect[1] - g,
                                           it.rect[2] + g, it.rect[3] + g)
                cells = self.near(r, wd / 2.0, sp)
                st.append(("pads" if k is not None else "hard", c, k, cells))
            if it.tid:
                terms.append((k, it))
        for a, b in bonds:
            fly.append(self.line_cells(a, b, self.gap))
        return st, fly, terms, noland

    def _apply(self, st, fly, noland, sign):
        for kind, c, k, cells in st:
            if kind == "hard":
                self.hard[c][cells] += sign
            else:
                self.pads[c][cells] += sign
                o = self.own.get((c, k))
                if o is None:
                    o = self.own[(c, k)] = np.zeros(self.n, np.int32)
                o[cells] += sign
        for cells in fly:
            self.fly[cells] += sign
        for cells in noland:
            self.noland[cells] += sign

    def put(self, owner, items=None, bonds=None):
        """Set part ``owner`` down (at ``items`` / ``bonds``, else where it was)."""
        if items is None:
            items, bonds = self.by_owner[owner]
        self.by_owner[owner] = (items, bonds)
        self._fixed, self._ways = None, {}
        st, fly, terms, noland = self._stamp(items, bonds)
        self._apply(st, fly, noland, +1)
        for k, it in terms:
            self.terms[k].setdefault(it.group, []).append((it.tid, it.rect))
        self.on[owner] = (st, fly, terms, noland)

    def lift(self, owner):
        self._fixed, self._ways = None, {}
        st, fly, terms, noland = self.on.pop(owner)
        self._apply(st, fly, noland, -1)
        for k, it in terms:
            g = self.terms[k][it.group]
            g.remove((it.tid, it.rect))
            if not g:
                del self.terms[k][it.group]

    # ---- the graph --------------------------------------------------------------------------
    def _graph(self, steps):
        from scipy.sparse import csr_matrix
        nx, ny, n, c = self.nx, self.ny, self.n, self.cell
        ids = np.arange(n)
        ii, jj = ids % nx, ids // nx
        src, dst, base, kind = [], [], [], []

        def add(m, s_off, d_off, delta, cost, k):
            s = ids[m]
            src.append(s + s_off)
            dst.append(s + delta + d_off)
            base.append(np.full(len(s), cost))
            kind.append(np.full(len(s), k))
        add(ii < nx - 1, 0, 0, 1, c, -1)
        add(ii > 0, 0, 0, -1, c, -1)
        add(jj < ny - 1, n, n, nx, c, -1)
        add(jj > 0, n, n, -nx, c, -1)
        add(ids >= 0, 0, n, 0, self.bend, -1)
        add(ids >= 0, n, 0, 0, self.bend, -1)
        self.spans = []
        if self.jumpers:
            lo, hi = int(math.ceil(self.jmin / c - 1e-9)), int(math.floor(self.jmax / c + 1e-9))
            if hi >= lo:
                ls = sorted({int(round(v)) for v in np.linspace(lo, hi, max(2, steps))})
                for L in ls:
                    # a jumper goes on in the direction its track runs
                    k = len(self.spans)
                    self.spans += [("h", L), ("v", L)]
                    add(ii < nx - L, 0, 0, L, 0.0, k)
                    add(ii >= L, 0, 0, -L, 0.0, k)
                    add(jj < ny - L, n, n, L * nx, 0.0, k + 1)
                    add(jj >= L, n, n, -L * nx, 0.0, k + 1)
        src, dst = np.concatenate(src), np.concatenate(dst)
        base, kind = np.concatenate(base), np.concatenate(kind)
        o = np.lexsort((dst, src))
        src, dst, base, kind = src[o], dst[o], base[o], kind[o]
        self.e_dst = (dst % n).astype(np.int64)
        self.e_base = base
        self.e_step = (base == c)
        self.e_jump = [np.nonzero(kind == k)[0] for k in range(len(self.spans))]
        # the low end of each jumper edge's span
        self.e_low = [np.minimum(src[e] % n, dst[e] % n) for e in self.e_jump]
        self.G = csr_matrix((base.copy(), dst, np.concatenate(
            ([0], np.cumsum(np.bincount(src, minlength=2 * n))))), shape=(2 * n, 2 * n))

    def _weights(self, cost, crossed, airc):
        """Edge weights for one net: ``cost`` per cell entered (um per um on top
        of the length; inf = blocked), ``crossed`` the cells worth jumping
        over, ``airc`` the per-cell price of a bond wire (inf = no-fly)."""
        d = self.G.data
        cd = cost[self.e_dst]
        d[:] = self.e_base * (1.0 + np.where(self.e_step, cd, 0.0))
        d[np.isinf(cd)] = INF
        if not self.spans:
            return
        nx, ny = self.nx, self.ny
        blocked = np.isinf(airc)
        air = np.where(blocked, 0.0, airc)
        cum = {}
        for ax in "hv":
            t = [m.reshape(ny, nx) for m in (blocked.astype(np.int64), crossed.astype(np.int64), air)]
            out = []
            for m in t:
                if ax == "h":
                    z = np.zeros((ny, nx + 1), m.dtype)
                    np.cumsum(m, axis=1, out=z[:, 1:])
                else:
                    z = np.zeros((ny + 1, nx), m.dtype)
                    np.cumsum(m, axis=0, out=z[1:, :])
                out.append(z)
            cum[ax] = out
        for k, (ax, L) in enumerate(self.spans):
            e, low = self.e_jump[k], self.e_low[k]
            high = low + (L if ax == "h" else L * nx)
            i, j = low % nx, low // nx
            zb, zc, za = cum[ax]
            if ax == "h":
                nb = zb[j, i + L + 1] - zb[j, i]
                ncr = zc[j, i + L] - zc[j, i + 1]
                a = za[j, i + L + 1] - za[j, i]
            else:
                nb = zb[j + L + 1, i] - zb[j, i]
                ncr = zc[j + L, i] - zc[j + 1, i]
                a = za[j + L + 1, i] - za[j, i]
            land = cost[self.e_dst[e]] * self.cell
            v = self.jcost + L * self.cell + a * self.cell + land
            v[(nb > 0) | (ncr <= 0) | (self._nl[low] > 0) | (self._nl[high] > 0)] = INF
            d[e] = v

    # ---- one net ----------------------------------------------------------------------------
    def pad_cells(self, rect, wd):
        """(target, aligned, off) cells of a pad for a track ``wd`` wide:
        the cells a connection may end on, those a track inside the pad's own
        width may use, and those overlapping it off that line (a landing on
        the pad's corner), which the pad's net keeps out of."""
        x0, y0, x1, y1 = rect
        c = self.cell
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        tx = max(c / 2.0 + 1e-6, (x1 - x0 - wd) / 2.0)
        ty = max(c / 2.0 + 1e-6, (y1 - y0 - wd) / 2.0)
        cells = self.near(rect, wd / 2.0, 0.0)
        if not len(cells):
            return cells, cells, cells
        dx = np.abs(self.xs[cells % self.nx] - cx)
        dy = np.abs(self.ys[cells // self.nx] - cy)
        inx, iny = dx <= tx + 1e-6, dy <= ty + 1e-6
        return cells[inx & iny], cells[inx | iny], cells[~(inx | iny)]

    def _within(self, cells, r, wd):
        """Those of ``cells`` where a track ``wd`` wide is all inside rect ``r``."""
        x, y = self.xs[cells % self.nx], self.ys[cells // self.nx]
        h = wd / 2.0 - 1e-6
        return cells[(x - h >= r[0]) & (x + h <= r[2]) & (y - h >= r[1]) & (y + h <= r[3])]

    def _fixed_arrays(self):
        """(rects, net or -1, spacing) of everything on the board now."""
        if self._fixed is None:
            its = [it for o in self.on for it in self.by_owner[o][0] if it.kind != "fly"]
            self._fixed = (np.array([it.rect for it in its]).reshape(-1, 4),
                           np.array([self.nid.get(it.net, -1) if it.net else -1 for it in its]),
                           np.array([0.0 if it.kind == "chip" else self.sp for it in its]))
        return self._fixed

    def tight(self, k) -> dict:
        """The tight cells of net k: on the way straight out of one of its
        pads, too near something by the grid, but not on the pad's own centre
        line. cell -> (x, y, axes): where the track runs there, and which of
        its coordinates (0 = x, 1 = y) are the pad's and not the grid's."""
        out = self._ways.get(k)
        if out is not None:
            return out
        out = self._ways[k] = {}
        c, net = self.cls[k], self.nets[k]
        wd, h, g = self.width[net], self.claim[net] / 2.0, self.cell
        own = self.own.get((c, k))
        rects, nets, sps = self._fixed_arrays()
        reach = wd / 2.0 + h + 2.0 * self.sp + g
        for grp in self.terms[k].values():
            for _t, r in grp:
                cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
                i0 = min(self.nx - 1, max(0, int(round(cx / g)) - 1))
                j0 = min(self.ny - 1, max(0, int(round(cy / g)) - 1))
                ni = int(((r[2] - r[0]) / 2.0 + reach) // g)
                nj = int(((r[3] - r[1]) / 2.0 + reach) // g)
                way = [(j0 * self.nx + i0, cx, cy, (0, 1))]
                way += [(j0 * self.nx + i, self.xs[i], cy, (1,))
                        for i in range(max(0, i0 - ni), min(self.nx, i0 + ni + 1)) if i != i0]
                way += [(j * self.nx + i0, cx, self.ys[j], (0,))
                        for j in range(max(0, j0 - nj), min(self.ny, j0 + nj + 1)) if j != j0]
                q = np.array([v[0] for v in way], np.int64)
                shut = (self.hard[c][q] + self.pads[c][q] - (own[q] if own is not None else 0)) > 0
                if not shut.any():
                    continue
                x = np.array([v[1] for v in way])[:, None]
                y = np.array([v[2] for v in way])[:, None]
                dx = np.maximum(0.0, np.maximum(rects[:, 0] - x, x - rects[:, 2]) - h)
                dy = np.maximum(0.0, np.maximum(rects[:, 1] - y, y - rects[:, 3]) - h)
                d2 = dx * dx + dy * dy
                hit = np.where(sps > 0, d2 < sps * sps - 1e-6,
                               (np.maximum(rects[:, 0] - x, x - rects[:, 2]) < h - 1e-6) &
                               (np.maximum(rects[:, 1] - y, y - rects[:, 3]) < h - 1e-6))
                e = self.edge + h - 1e-6
                bad = (hit & (nets != k)).any(axis=1) | (
                    (x < e) | (x > self.w - e) | (y < e) | (y > self.h - e))[:, 0]
                # only as far as the way is open from the pad
                for v, sh, b in zip(way, shut, bad):
                    if sh and not b:
                        out.setdefault(int(v[0]), (float(v[1]), float(v[2]), v[3]))
        return out

    def _beside(self, cell, x, y):
        """``cell`` and the grid cell on the other side of (x, y)."""
        i, j = cell % self.nx, cell // self.nx
        i2 = i + int(np.sign(x - self.xs[i])) if abs(x - self.xs[i]) > 1e-6 else i
        j2 = j + int(np.sign(y - self.ys[j])) if abs(y - self.ys[j]) > 1e-6 else j
        return [b * self.nx + a for a in {i, i2} for b in {j, j2}
                if 0 <= a < self.nx and 0 <= b < self.ny]

    def _reach(self, axes) -> tuple:
        """How far (x, y) a track on a tight cell may run on off the grid: one
        cell along its way, where it steps back to the grid line."""
        return (0.0, 0.0) if len(axes) == 2 else \
            (0.0, self.cell) if axes[0] == 0 else (self.cell, 0.0)

    def _others_at(self, k, cell, x, y, axes) -> int:
        """How many other nets' routed copper a track of net k at (x, y) -- a
        tight cell -- is too near, measured where that copper really is."""
        c = self.cls[k]
        mine = self.routes.get(k)
        me = 1 if mine is not None and mine.halo is not None else 0
        rx, ry = self._reach(axes)
        near = [q for u in ((-1, 0, 1) if rx or ry else (0,))
                for b in self._beside(cell, x, y)
                for q in (b + u * (1 if rx else self.nx),) if 0 <= q < self.n]
        if not any(self.occ[c][q] > me for q in near):
            return 0
        n = 0
        for q, R in self.routes.items():
            if q == k or not len(R.pos):
                continue
            s = (self.claim[self.nets[k]] + self.claim[self.nets[q]]) / 2.0
            d = np.maximum(0.0, np.abs(R.pos - (x, y)) - s - self._reach(axes))
            if ((d * d).sum(axis=1) < self.sp ** 2 - 1e-6).any():
                n += 1
        return n

    def route_net(self, k, pf, hard=False):
        """Route net ``k`` from nothing. ``pf`` prices the space other nets
        use now; ``hard``: that space may not be used at all."""
        net, c = self.nets[k], self.cls[k]
        wd = self.width[net]
        R = NetRoute()
        groups = [g for _g, g in sorted(self.terms[k].items())]
        self.routes[k] = R
        if len(groups) < 2:
            return R
        own = self.own.get((c, k))
        blocked = self.hard[c] > 0
        foreign = self.pads[c] - own if own is not None else self.pads[c]
        blocked |= foreign > 0
        occ = self.occ[c]                       # this net is off the board now
        cost = self.hist + pf * occ
        if hard:
            blocked |= occ > 0
        crossed = blocked | (occ > 0)
        cost = np.where(blocked, INF, cost)
        # its own pads: straight out along the centre, no corner landings
        pc = []
        align, off = [], []
        for g in groups:
            tgt = []
            for _tid, r in g:
                t, al, of = self.pad_cells(r, wd)
                tgt.append(t)
                align.append(al)
                off.append(of)
                # inside its own pad copper a track changes nothing
                cost[self._within(t, r, wd)] = 0.0
            pc.append(np.unique(np.concatenate(tgt)))
        off = np.setdiff1d(np.concatenate(off), np.concatenate(align))
        cost[off] = INF
        # a jumper's land is as wide both ways: none on a tight cell
        self._nl = self.noland
        if self.tight(k):
            self._nl = self.noland.copy()
            self._nl[list(self.tight(k))] = 1
        for q, (x, y, ax) in self.tight(k).items():
            m = self._others_at(k, q, x, y, ax)
            cost[q] = INF if hard and m else self.hist[q] + pf * m
            crossed[q] = m > 0
        airc = np.where(self.fly > 0, INF, self.ahist + pf * self.air)
        if hard:
            airc = np.where(self.air > 0, INF, airc)
        if not self.compiled:
            self._weights(cost, crossed, airc)
        n = self.n
        tids = [g[0][0] for g in groups]
        # grow from the pad group nearest the middle of the net
        cen = [np.mean([[(r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0] for _t, r in g], axis=0)
               for g in groups]
        mid = np.mean(cen, axis=0)
        first = int(np.argmin([np.hypot(*(p - mid)) for p in cen]))
        tree, tree_id = pc[first], tids[first]
        left = [i for i in range(len(groups)) if i != first]
        own_air = []
        while left:
            tree = tree[np.isfinite(cost[tree])]
            best = path = None
            for _again in range(6):
                best = self._search(tree, left, pc, cost, crossed, airc)
                if best is None:
                    break
                cells, jumps, run = self._trace(best[2], best[3])
                bad = self._own_clash(jumps)
                if bad is None:
                    path = (cells, jumps)
                    break
                # two of its own jumpers too close (sharing a land, say): not
                # that one, look again
                airc[self.line_cells(self.xy(bad[0]), self.xy(bad[1]), 0.6 * self.cell)] = INF
                if not self.compiled:
                    self._weights(cost, crossed, airc)
            if path is None:
                # no way from this tree: one open connection, go on from the next pads
                i = min(left, key=lambda i: float(np.hypot(*(cen[i] - cen[first]))))
                R.open.append((tree_id, tids[i]))
                left.remove(i)
                tree, tree_id, first = pc[i], tids[i], i
                continue
            i = best[1]
            cells, jumps = path
            R.length += run
            R.conns.append({"cells": cells, "jumps": jumps, "from": tree_id, "to": tids[i]})
            left.remove(i)
            tree = np.unique(np.concatenate((tree, np.array(cells, np.int64), pc[i])))
            if jumps and left:
                # this net's next jumper may not cross the one just laid
                for a, b in jumps:
                    own_air.append(self.line_cells(self.xy(a), self.xy(b), self.gap))
                m = np.concatenate(own_air)
                airc[m] = INF
                if not self.compiled:
                    self._weights(cost, crossed, airc)
        return R

    def _trace(self, node, pred):
        """(cells, jumps, length) of the path that ends in state ``node``."""
        n, path = self.n, [node]
        while pred[node] >= 0:
            node = int(pred[node])
            path.append(node)
        path.reverse()
        cells, jumps, run = [path[0] % n], [], 0.0
        for a, b in zip(path, path[1:]):
            a, b = a % n, b % n
            if a == b:
                continue
            if abs(b - a) not in (1, self.nx):
                jumps.append((a, b))
                run += abs(b - a) * self.cell / (1 if abs(b - a) < self.nx else self.nx)
            else:
                run += self.cell
            cells.append(b)
        return cells, jumps, run

    def _own_clash(self, jumps):
        """The second of two jumpers in ``jumps`` nearer each other than bond
        wires may be, or None."""
        for i, (a, b) in enumerate(jumps):
            for c, d in jumps[i + 1:]:
                if SR._seg_seg_dist(*self.xy(a), *self.xy(b), *self.xy(c), *self.xy(d)) < self.gap - 1e-6:
                    return c, d
        return None

    def _search(self, tree, left, pc, cost, crossed, airc):
        """The cheapest way from the cells ``tree`` to the nearest of the pad
        groups ``left``: (cost, group, end state, predecessors) or None."""
        if not len(tree):
            return None
        n, nx = self.n, self.nx
        if self.compiled:
            t = np.concatenate([pc[i] for i in left])
            t = t[np.isfinite(cost[t])]
            if not len(t):
                return None
            goal = np.zeros(n, np.bool_)
            goal[t] = True
            i, j = t % nx, t // nx
            box = (int(i.min()), int(j.min()), int(i.max()), int(j.max()))
            while True:
                self._tick += 1
                u, d = KN.search(nx, self.ny, self.cell, cost, crossed, airc, self._nl, goal, tree, box,
                                 self.bend, self.jcost, self.lo, self.hi, self._dist, self._pred,
                                 self._seen, self._tick, self._hk, self._hv)
                if u != -2:
                    break
                self._hk = np.zeros(2 * len(self._hk))             # the heap was too small
                self._hv = np.zeros(2 * len(self._hv), np.int64)
            if u < 0:
                return None
            return d, next(i for i in left if (pc[i] == u % n).any()), int(u), self._pred
        from scipy.sparse.csgraph import dijkstra
        dist, pred, _src = dijkstra(self.G, indices=np.concatenate((tree, tree + n)),
                                    min_only=True, return_predecessors=True)
        dm = np.minimum(dist[:n], dist[n:])
        best = None
        for i in left:
            t = pc[i]
            if len(t):
                q = int(t[np.argmin(dm[t])])
                if dm[q] < INF and (best is None or dm[q] < best[0]):
                    best = (float(dm[q]), i, q if dist[q] <= dist[q + n] else q + n, pred)
        return best

    def _finish(self, k):
        """Work out the space route ``k`` claims and put it on the maps."""
        R = self.routes[k]
        cells = [c for q in R.conns for c in q["cells"]]
        R.cells = np.unique(np.array(cells, np.int64)) if cells else np.empty(0, np.int64)
        R.jumps = [j for q in R.conns for j in q["jumps"]]
        way = self.tight(k)
        R.tight = {int(c): way[int(c)] for c in R.cells if int(c) in way} if way else {}
        R.pos = np.stack((self.xs[R.cells % self.nx], self.ys[R.cells // self.nx]), axis=1)
        wd = self.claim[self.nets[k]]
        if not R.tight:
            R.halo = self._halo(R.cells, wd)
        else:
            at = np.array([int(c) in R.tight for c in R.cells])
            R.pos[at] = [R.tight[int(c)][:2] for c in R.cells[at]]
            h = wd / 2.0
            R.halo = [np.unique(np.concatenate(
                [g] + [self.near((x - h - u, y - h - v, x + h + u, y + h + v), wc / 2.0, self.sp)
                       for x, y, ax in R.tight.values() for u, v in (self._reach(ax),)]))
                for g, wc in zip(self._halo(R.cells[~at], wd), self.classes)]
        for c, h in enumerate(R.halo):
            self.occ[c][h] += 1
        # its bond wires claim twice half the gap between them
        R.air = (np.unique(np.concatenate([self.line_cells(self.xy(a), self.xy(b), self.gap)
                                           for a, b in R.jumps]))
                 if R.jumps else np.empty(0, np.int64))
        self.air[R.air] += 1

    def _halo(self, cells, wd):
        """Per width class: the cells where that class's track would come within
        the spacing of this copper (squares ``wd`` on ``cells``)."""
        out = []
        for wc in self.classes:
            key = (wd, wc)
            K = self._kern.get(key)
            if K is None:
                r = int(math.ceil(((wd + wc) / 2.0 + self.sp) / self.cell))
                v = np.arange(-r, r + 1) * self.cell
                d = np.maximum(0.0, np.abs(v) - (wd + wc) / 2.0)
                m = (d[None, :] ** 2 + d[:, None] ** 2) < self.sp ** 2 - 1e-6
                jj, ii = np.nonzero(m)
                K = self._kern[key] = (ii - r, jj - r)
            if not len(cells):
                out.append(np.empty(0, np.int64))
                continue
            i = (cells % self.nx)[:, None] + K[0][None, :]
            j = (cells // self.nx)[:, None] + K[1][None, :]
            ok = (i >= 0) & (i < self.nx) & (j >= 0) & (j < self.ny)
            mask = np.zeros(self.n, bool)
            mask[(j * self.nx + i)[ok]] = True
            out.append(np.nonzero(mask)[0])
        return out

    def adopt(self, other: "Router") -> None:
        """Take over ``other``'s routes (same design, same or a coarser grid
        that this one's cell divides); nets that no longer fit are left out."""
        m = int(round(other.cell / self.cell))
        if abs(m * self.cell - other.cell) > 1e-6:
            return
        here = lambda q: ((q // other.nx + 1) * m - 1) * self.nx + (q % other.nx + 1) * m - 1
        for k2, src in other.routes.items():
            k = self.nid.get(other.nets[k2])
            if k is None:
                continue
            R = NetRoute()
            R.open, R.length = list(src.open), src.length
            for q in src.conns:
                js, cells = set(q["jumps"]), [here(q["cells"][0])]
                for a, b in zip(q["cells"], q["cells"][1:]):
                    ha, hb = here(a), here(b)
                    if (a, b) in js:
                        cells.append(hb)
                    else:
                        d = (hb - ha) // m
                        cells += [ha + d * i for i in range(1, m + 1)]
                R.conns.append({"cells": cells, "jumps": [(here(a), here(b)) for a, b in q["jumps"]],
                                "from": q["from"], "to": q["to"]})
            self.rip(k)
            self.routes[k] = R
            self._finish(k)
            if self.stale(k):
                self.rip(k)

    def complete(self, rounds: int = 40, cancel=None) -> None:
        """Finish a taken-over routing: route what is missing or open, end
        with no overlap, take out what it no longer needs."""
        dirty = {k for k in range(len(self.nets)) if k not in self.routes or self.routes[k].open
                 or any(len(v) for v in self.clash(k))}
        if dirty:
            self.negotiate(dirty=dirty, rounds=rounds, patience=12, cancel=cancel)
        self.settle(cancel=cancel)
        self.polish(cancel=cancel)

    def rip(self, k):
        R = self.routes.pop(k, None)
        if R is None or R.halo is None:
            return
        for c, h in enumerate(R.halo):
            self.occ[c][h] -= 1
        self.air[R.air] -= 1

    def lay(self, k, pf, hard=False):
        self.rip(k)
        self.route_net(k, pf, hard)
        self._finish(k)

    # ---- conflicts ---------------------------------------------------------------------------
    def _span(self, a, b):
        lo, hi = min(a, b), max(a, b)
        st = 1 if hi - lo < self.nx else self.nx
        return np.arange(lo, hi + 1, st)

    def clash(self, k) -> tuple:
        """(cells of route k too near other nets' copper or pads, cells of its
        bond wires too near others')."""
        R, c = self.routes[k], self.cls[k]
        q = R.cells
        if not len(q):
            return q, q
        bad = q[self.occ[c][q] > 1]
        if R.tight:
            bad = np.array([v for v in bad if int(v) not in R.tight] +
                           [v for v, (x, y, ax) in R.tight.items()
                            if self._others_at(k, v, x, y, ax)], np.int64)
        jb = []
        for a, b in R.jumps:
            s = self._span(a, b)
            jb.append(s[self.air[s] > 1])
        return bad, (np.concatenate(jb) if jb else np.empty(0, np.int64))

    def stale(self, k) -> bool:
        """Does route ``k`` run through something fixed now (a part was set
        down on it), or jump over it?"""
        R, c = self.routes.get(k), self.cls[k]
        if R is None:
            return True
        q = R.cells
        if len(q):
            own = self.own.get((c, k))
            f = self.hard[c][q] + self.pads[c][q] - (own[q] if own is not None else 0)
            if f.any():
                # inside its own pad the track is the pad
                ok = np.zeros(self.n, bool)
                for g in self.terms[k].values():
                    for _t, r in g:
                        wd = self.width[self.nets[k]]
                        ok[self._within(self.pad_cells(r, wd)[0], r, wd)] = True
                ok[list(self.tight(k))] = True
                if (f[~ok[q]] > 0).any():
                    return True
        return any((self.fly[self._span(a, b)] > 0).any() or self.noland[a] or self.noland[b]
                   or a in self.tight(k) or b in self.tight(k) for a, b in R.jumps)

    # ---- negotiation --------------------------------------------------------------------------
    def order(self, ks=None):
        def key(k):
            ps = [r for g in self.terms[k].values() for _t, r in g]
            if not ps:
                return 0.0
            return (max(r[2] for r in ps) - min(r[0] for r in ps)
                    + max(r[3] for r in ps) - min(r[1] for r in ps))
        return sorted(range(len(self.nets)) if ks is None else ks, key=lambda k: (key(k), k))

    def negotiate(self, dirty=None, rounds: int = 30, pf: float = PF0, cancel=None,
                  on_round=None, deadline: Optional[float] = None, patience: int = 0,
                  leave=()) -> int:
        """Route the ``dirty`` nets (None: all), then whatever clashes, round
        after round until nothing does. Returns the clashing nets left.
        ``patience``: stop after this many rounds without fewer clashes.
        ``leave``: nets whose clashes are not this call's business."""
        todo = self.order(dirty)
        best, stall = 10 ** 9, 0
        bad = set()
        for r in range(max(1, rounds)):
            for k in todo:
                self.lay(k, pf)
                if (cancel and cancel()) or (deadline and time.time() > deadline):
                    rounds = 0
                    if all(q in self.routes for q in range(len(self.nets))):
                        break
            bad = set()
            cells = 0
            for k in list(self.routes):
                if k in leave:
                    continue
                b, jb = self.clash(k)
                if len(b) or len(jb):
                    bad.add(k)
                    cells += len(b) + len(jb)
                    self.hist[b] += HIST
                    self.ahist[jb] += HIST
            if on_round:
                on_round(r + 1, bad, cells)
            if not bad or not rounds:
                break
            if cells < best:
                best, stall = cells, 0
            else:
                stall += 1
                if patience and stall >= patience:
                    break
            pf = min(PF_MAX, pf * PF_GROW)
            todo = self.order(bad)
        return len(bad)

    def settle(self, sweeps: int = 3, cancel=None) -> None:
        """Take off what still clashes -- the net clashing most first -- then
        lay those nets again in the space that is really free. From here on
        there is no overlap; what finds no way is open."""
        ripped = []
        while True:
            worst = None
            for k in list(self.routes):
                b, jb = self.clash(k)
                v = len(b) + 3 * len(jb)
                if v and (worst is None or v > worst[0]):
                    worst = (v, k)
            if worst is None:
                break
            self.rip(worst[1])
            ripped.append(worst[1])
        for k in self.order(ripped):
            self.lay(k, 0.0, hard=True)
        self.rescue(sweeps, cancel)

    def rescue(self, sweeps: int = 3, cancel=None) -> None:
        """Rip-up and reroute for what is open: the open net goes in as if it
        paid a little for others' space, the nets it runs over are laid again
        round it; kept only if the board is better for it."""
        for _s in range(sweeps):
            better = False
            for k in [k for k in self.routes if self.routes[k].open]:
                if cancel and cancel():
                    return
                if not self.routes[k].open:
                    continue
                for pf in (4.0, 12.0):
                    before, snap = self.score(), self.snapshot()
                    self.lay(k, pf)
                    hit = [q for q in self.routes if q != k
                           and np.intersect1d(self.routes[q].cells, self.routes[k].halo[self.cls[q]],
                                              assume_unique=True).size]
                    hit += [q for q in self.routes if q != k and q not in hit
                            and len(self.clash(q)[1])]
                    for q in hit:
                        self.rip(q)
                    self.lay(k, 0.0, hard=True)
                    for q in self.order(hit):
                        self.lay(q, 0.0, hard=True)
                    if self.score() < before:
                        better = True
                        break
                    self.restore(snap)
            if not better:
                return

    def polish(self, passes: int = 2, cancel=None) -> None:
        """Lay each net again in what is free now, and keep it where that is
        fewer jumpers or shorter: takes out jumpers and detours the finished
        board no longer needs."""
        for _p in range(passes):
            gain = False
            for k in reversed(self.order()):
                if cancel and cancel():
                    return
                before, snap = self.score(), self.snapshot()
                self.lay(k, 0.0, hard=True)
                if self.score() < before - 1.0:
                    gain = True
                else:
                    self.restore(snap)
            if not gain:
                return

    # ---- state ----------------------------------------------------------------------------------
    def snapshot(self):
        return (self.occ.copy(), self.air.copy(), dict(self.routes))

    def restore(self, s):
        self.occ[:], self.air[:] = s[0], s[1]
        self.routes = dict(s[2])

    def open_count(self) -> int:
        return sum(len(R.open) for R in self.routes.values())

    def jumper_count(self) -> int:
        return sum(len(R.jumps) for R in self.routes.values())

    def connections(self) -> int:
        return sum(max(0, len(g) - 1) for g in self.terms.values())

    def length(self) -> float:
        return sum(R.length for R in self.routes.values())

    def score(self, open_cost: float = 60000.0) -> float:
        """um: track length + the jumpers' price + a heavy price per open one."""
        return self.length() + self.jcost * self.jumper_count() + open_cost * self.open_count()

    # ---- the result -------------------------------------------------------------------------------
    def _clear(self, k, a, b, w, rects) -> bool:
        """Leg a-b (width w) keeps the spacing from every rect of other nets."""
        x0, x1 = min(a[0], b[0]) - w / 2.0, max(a[0], b[0]) + w / 2.0
        y0, y1 = min(a[1], b[1]) - w / 2.0, max(a[1], b[1]) + w / 2.0
        for net, sp, r in rects:
            if net == k:
                continue
            dx = max(0.0, r[0] - x1, x0 - r[2])
            dy = max(0.0, r[1] - y1, y0 - r[3])
            if sp <= 0:
                if dx <= 0 and dy <= 0 and not (dx == dy == 0 and
                                                (r[0] >= x1 or x0 >= r[2] or r[1] >= y1 or y0 >= r[3])):
                    return False
            elif dx * dx + dy * dy < sp * sp - 1e-6:
                return False
        e = self.edge - 1e-6
        return x0 >= e and y0 >= e and x1 <= self.w - e and y1 <= self.h - e

    def _pieces(self, k):
        """Route k as polylines (um) between pads, joins and jumper lands, and
        its jumpers [((x, y), (x, y))]."""
        lines, jumps = [], []
        for q in self.routes[k].conns:
            js = set(q["jumps"])
            cur = [q["cells"][0]]
            for a, b in zip(q["cells"], q["cells"][1:]):
                if (a, b) in js:
                    lines.append(cur)
                    jumps.append((self.xy(a), self.xy(b)))
                    cur = [b]
                else:
                    cur.append(b)
            lines.append(cur)
        out = []
        for cur in lines:
            pts = []
            for c in cur:
                p = self.xy(c)
                if len(pts) >= 2 and ((pts[-1][0] == pts[-2][0] == p[0]) or
                                      (pts[-1][1] == pts[-2][1] == p[1])):
                    pts[-1] = p
                else:
                    pts.append(p)
            if len(pts) >= 2:
                out.append(pts)
        return out, jumps

    def _on_tight(self, k, a, b) -> bool:
        """Does leg a-b run along a tight way of net k (as drawn)?"""
        for x, y, axes in self.routes[k].tight.values():
            for ax in axes:
                v = (x, y)
                if abs(a[ax] - v[ax]) < 0.5 and abs(b[ax] - v[ax]) < 0.5 and \
                        min(a[1 - ax], b[1 - ax]) - 0.5 <= v[1 - ax] <= max(a[1 - ax], b[1 - ax]) + 0.5:
                    return True
        return False

    def _draw_tight(self, lines, fixed, legs) -> list:
        """Move the legs that use tight cells off the grid onto their pads'
        centre lines. First every net's tight part, with a step (under a grid
        cell) back to the grid line after it -- just what was routed; then,
        where the spacing allows, the whole leg goes over and the step with
        it. -> issues, for a leg that could not be placed."""
        moved = []
        for k in lines:
            tight = self.routes[k].tight
            if not tight:
                continue
            grid = {self.xy(c): v for c, v in tight.items()}
            for li, ln in enumerate(lines[k]):
                pts, k2 = [list(p) for p in ln], len(ln) - 1
                steps = {}                           # leg -> [(from, to, lateral)] on the leg
                for i in range(k2):
                    a, b = ln[i], ln[i + 1]
                    ax = 0 if a[0] == b[0] else 1            # the coordinate the leg keeps
                    lo, hi = sorted((a[1 - ax], b[1 - ax]))
                    on = sorted((g[1 - ax], v[ax]) for g, v in grid.items()
                                if ax in v[2] and g[ax] == a[ax] and lo <= g[1 - ax] <= hi)
                    if on:
                        steps[i] = (ax, on)
                if not steps:
                    # a branch that starts or ends on a tight cell
                    for e in (0, -1):
                        v = grid.get(tuple(ln[e]))
                        if v is not None:
                            o = 1 if e == 0 else -2
                            ax = 1 if ln[e][0] == ln[o][0] else 0    # along the leg
                            if ax in v[2]:
                                pts[e][ax] = v[ax]
                    lines[k][li] = [tuple(p) for p in pts]
                    continue
                whole = [list(p) for p in ln]
                for i, (ax, on) in steps.items():
                    whole[i][ax] = whole[i + 1][ax] = on[0][1]
                one = all(abs(v - on[0][1]) < 0.5 for ax, on in steps.values() for _u, v in on)
                self._tight_ends(ln, whole, grid)
                # leg by leg, back to the grid line where the way opens
                out = [tuple(ln[0])]
                for i in range(k2):
                    a, b = ln[i], ln[i + 1]
                    if i in steps:
                        ax, on = steps[i]
                        d = 1.0 if b[1 - ax] > a[1 - ax] else -1.0
                        runs = []
                        for u, v in (on if d > 0 else on[::-1]):
                            if runs and abs(runs[-1][2] - v) < 0.5 and \
                                    abs(u - runs[-1][1]) <= 3.5 * self.cell:
                                runs[-1][1] = u
                            else:
                                runs.append([u, u, v])
                        at = lambda along, lat: (lat, along) if ax == 0 else (along, lat)
                        for u0, u1, v in runs:
                            if (u0 - a[1 - ax]) * d > 0.5:
                                u = u0 - d * self.cell
                                out += [at(u, a[ax]), at(u, v)]
                            else:
                                out[-1] = at(out[-1][1 - ax], v)
                            if (b[1 - ax] - u1) * d > 0.5:
                                u = u1 + d * self.cell
                                out += [at(u, v), at(u, a[ax])]
                            else:
                                out.append(at(u1, v))
                                a = at(a[1 - ax], v)
                        if out[-1][1 - ax] != b[1 - ax]:
                            out.append(at(b[1 - ax], out[-1][ax]))
                    else:
                        ax = 0 if a[0] == b[0] else 1
                        q = list(b)
                        q[ax] = out[-1][ax]
                        out.append(tuple(q))
                new = [list(p) for i, p in enumerate(out) if i == 0 or p != out[i - 1]]
                self._tight_ends(ln, new, grid)
                if not all(a[0] == b[0] or a[1] == b[1] for a, b in zip(new, new[1:])):
                    new = whole
                lines[k][li] = [tuple(p) for p in new]
                moved.append((k, li, [tuple(p) for p in whole] if one else None))

        def clear(k, seq):
            other = fixed + [x for q in lines if q != k for x in legs(q)]
            return all(self._clear(k, a, b, self.width[self.nets[k]], other)
                       for a, b in zip(seq, seq[1:]))
        for k, li, whole in moved:
            if whole and clear(k, whole):
                lines[k][li] = whole
        # judged once every net's tracks are where they will be drawn
        issues = []
        for k, li, _whole in moved:
            ln = lines[k][li]
            if not clear(k, ln):
                issues.append({"severity": "WARNING", "code": "SPACING", "ref": self.nets[k],
                               "message": f"{self.nets[k]}: the way out of a pad near "
                                          f"({ln[0][0]:.0f}, {ln[0][1]:.0f}) is nearer other "
                                          "copper than the spacing -- check it with DRC"})
        return issues

    def _tight_ends(self, ln, new, grid):
        """An end on a tight pad's own cell goes on to the pad's centre."""
        for e, o in ((0, 1), (-1, -2)):
            v = grid.get(tuple(ln[e]))
            if v is not None and len(v[2]) == 2 and len(new) > 1:
                ax = 1 if abs(new[e][0] - new[o][0]) < 0.5 else 0
                new[e][ax] = v[ax]

    def _to_centres(self, lines, fixed, legs):
        """Run each track that stops inside a pad less than a grid cell short
        of its centre on to the centre (across the pad's own copper; the spacing is checked)."""
        for k in lines:
            w = self.width[self.nets[k]]
            pads = [r for g in self.terms[k].values() for _t, r in g]
            for li, ln in enumerate(lines[k]):
                for end in (0, -1):
                    p, q = ln[end], ln[1] if end == 0 else ln[-2]
                    pad = next((r for r in pads if r[0] <= p[0] <= r[2] and r[1] <= p[1] <= r[3]), None)
                    ax = 1 if p[0] == q[0] else 0           # the axis the leg runs along
                    if pad is None or p[1 - ax] != q[1 - ax]:
                        continue
                    mid = (pad[ax] + pad[ax + 2]) / 2.0
                    if (mid - p[ax]) * (p[ax] - q[ax]) <= 0.5 or \
                            abs(mid - p[ax]) > self.cell + 0.5:
                        continue         # there, past it, or well inside a big pad already
                    new = (mid, p[1]) if ax == 0 else (p[0], mid)
                    other = fixed + [x for q2 in lines if q2 != k for x in legs(q2)]
                    if self._clear(k, p, new, w, other):
                        ln[end] = new

    def result(self, seconds: float = 0.0, stopped: bool = False) -> dict:
        """The routing as the engines' common result dict."""
        lines, jumps = {}, {}
        for k in self.routes:
            lines[k], jumps[k] = self._pieces(k)
        rects = [(self.nid.get(it.net, -1), 0.0 if it.kind == "chip" else self.sp, it.rect)
                 for its, _b in self.by_owner.values() for it in its if it.kind != "fly"]
        hl = self.land / 2.0

        def legs(k):
            w = self.width[self.nets[k]] / 2.0
            return [(k, self.sp, (min(a[0], b[0]) - w, min(a[1], b[1]) - w,
                                  max(a[0], b[0]) + w, max(a[1], b[1]) + w))
                    for ln in lines[k] for a, b in zip(ln, ln[1:])]
        lands = [(k, self.sp, (p[0] - hl, p[1] - hl, p[0] + hl, p[1] + hl))
                 for k in jumps for j in jumps[k] for p in j]
        issues = self._draw_tight(lines, rects + lands, legs)
        # line each track up on the centre line of the pad it enters
        for k in lines:
            w = self.width[self.nets[k]]
            pads = [r for g in self.terms[k].values() for _t, r in g]
            other = None
            for li, ln in enumerate(lines[k]):
                for end in (0, -1):
                    ln = lines[k][li]
                    p = ln[end]
                    pad = next((r for r in pads if r[0] <= p[0] <= r[2] and r[1] <= p[1] <= r[3]), None)
                    if pad is None:
                        continue
                    q = ln[1] if end == 0 else ln[-2]
                    ax = 0 if p[0] == q[0] else 1           # the coordinate the leg keeps
                    want = (pad[ax] + pad[ax + 2]) / 2.0
                    if abs(want - p[ax]) < 0.5 or abs(want - p[ax]) > self.cell:
                        continue
                    if len(ln) == 2:                        # both ends on it: only a shared line
                        if not any(r[0] <= q[0] <= r[2] and r[1] <= q[1] <= r[3] and
                                   abs((r[ax] + r[ax + 2]) / 2.0 - want) < 0.5 for r in pads):
                            continue
                    if self._on_tight(k, ln[0] if end == 0 else ln[-1], q):
                        continue                            # lined up already
                    seq = ln if end == 0 else ln[::-1]
                    new = [list(v) for v in seq]
                    new[0][ax] = new[1][ax] = want
                    new = [tuple(v) for v in new]
                    if other is None:
                        other = rects + lands + [x for k2 in lines if k2 != k for x in legs(k2)]
                    if all(self._clear(k, a, b, w, other) for a, b in zip(new[:3], new[1:3])):
                        # nothing else of this net may hang on the moved leg
                        a, b = seq[0], seq[1]
                        hang = any(v is not seq[0] and v is not seq[1] and
                                   min(a[0], b[0]) <= v[0] <= max(a[0], b[0]) and
                                   min(a[1], b[1]) <= v[1] <= max(a[1], b[1])
                                   for lj, l2 in enumerate(lines[k]) if lj != li
                                   for v in (l2[0], l2[-1])
                                   if not (pad[0] <= v[0] <= pad[2] and pad[1] <= v[1] <= pad[3]))
                        if not hang:
                            lines[k][li] = new if end == 0 else new[::-1]
        self._to_centres(lines, rects + lands, legs)
        iv = lambda p: {"x": int(round(p[0])), "y": int(round(p[1]))}
        layer = self.P.layers[0]
        traces, pads_, wires, unrouted, nj, L = [], [], [], [], 0, 0.0
        for k in sorted(self.routes):
            net = self.nets[k]
            for ln in lines[k]:
                pts = [iv(p) for p in ln]
                L += sum(abs(a["x"] - b["x"]) + abs(a["y"] - b["y"]) for a, b in zip(pts, pts[1:]))
                traces.append({"net": net, "layer": layer, "widthUm": int(round(self.width[net])),
                               "points": pts})
            for a, b in jumps[k]:
                nj += 1
                ids = ("JL_%s_%d" % (net, nj), "JL2_%s_%d" % (net, nj))
                for i_, p in zip(ids, (a, b)):
                    pads_.append({"id": i_, "net": net, "layer": layer, "position": iv(p),
                                  "widthUm": int(round(self.land)), "heightUm": int(round(self.land)),
                                  "role": "JUMPER_LAND"})
                wires.append({"id": "JW_%s_%d" % (net, nj), "net": net,
                              "from": {"kind": "SUBSTRATE_PAD", "pad": ids[0]},
                              "to": {"kind": "SUBSTRATE_PAD", "pad": ids[1]}})
            unrouted += [{"net": net, "from": a, "to": b} for a, b in self.routes[k].open]
        design = copy.deepcopy(self.design)
        design["substratePads"] = list(design.get("substratePads") or []) + pads_
        design["wires"] = list(design.get("wires") or []) + wires
        conns = self.connections()
        return {"design": design, "traces": traces, "crossovers": [], "windows": [],
                "unrouted": unrouted, "issues": issues,
                "stats": {"connections": conns, "routed": conns - len(unrouted), "jumpersAdded": nj,
                          "crossoversAdded": 0, "fingersAdded": 0, "windows": 0,
                          "traceLengthUm": int(L), "gridUm": int(self.cell), "stopped": stopped,
                          "seconds": round(seconds, 1), "engine": "planar"}}


def route(design: dict, nofly=(), cell: float = 100.0, rounds: int = 40,
          jumper_cost: float = 8000.0, jumper_max: Optional[float] = None,
          max_jumpers: int = 0, jumpers: Optional[bool] = None,
          time_budget: Optional[float] = None, on_line=None, cancel=None,
          start: Optional["Router"] = None, **_ignored) -> dict:
    """Route ``design`` on one conductor. ``jumper_cost``: um of track one
    jumper is worth. ``max_jumpers`` (0 = no limit): connections over the
    limit are left open. ``nofly``: see items_of(). ``start``: a routed
    Router of the same design to go on from."""
    say = on_line or (lambda _m: None)
    t0 = time.time()
    R = Router(design, nofly, cell=cell, jumper_cost=jumper_cost, jumper_max=jumper_max,
               jumpers=jumpers)
    say(f"planar router: {R.nx} x {R.ny} grid ({cell:g} um), {len(R.nets)} nets, "
        f"{R.connections()} connections, jumpers {R.jmin / 1000:g}-{R.jmax / 1000:g} mm")
    stop = lambda: bool(cancel and cancel())

    def note(r, bad, cells):
        if r <= 3 or r % 5 == 0 or not bad:
            say(f"  round {r}: {len(bad)} net(s) overlapping ({cells} cells), "
                f"{R.jumper_count()} jumper(s), {R.open_count()} with no way")
    if start is not None:
        R.adopt(start)
        R.complete(rounds, cancel)
    else:
        R.negotiate(rounds=rounds, cancel=cancel, on_round=note,
                    deadline=t0 + time_budget if time_budget else None)
        R.settle(cancel=cancel)
        R.polish(cancel=cancel)
    if max_jumpers and R.jumper_count() > max_jumpers:
        for k in sorted(R.routes, key=lambda k: -len(R.routes[k].jumps)):
            if R.jumper_count() <= max_jumpers:
                break
            rec = R.routes[k]
            R.rip(k)
            keep = NetRoute()
            keep.open = list(rec.open)
            for q in rec.conns:
                (keep.open.append((q["from"], q["to"])) if q["jumps"] else keep.conns.append(q))
            R.routes[k] = keep
            R._finish(k)
    res = R.result(time.time() - t0, stop())
    st = res["stats"]
    say(f"done in {time.time() - t0:.1f} s: {st['routed']}/{st['connections']} routed, "
        f"{st['jumpersAdded']} jumper(s), {st['traceLengthUm'] / 1000:.0f} mm of track")
    return res

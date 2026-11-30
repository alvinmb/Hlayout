# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Capacity-mesh routability scorer (prototype).

A global router on free-space regions instead of grid cells: PathFinder's
negotiated congestion over a few hundred rectangles, no copper. It predicts
how many connections the real PathFinder will route for a placement.

Built from the maps ``pathfinder.route(design, _maps_only=True)`` returns
(the routability check already builds them):

  * regions -- maximal free rectangles of the common free map (``maps1`` at
    the widest margin, no net's pad halo), at most ``max_side`` cells a side;
  * ports -- the edges two regions share; capacity = the tracks whose
    centre lines fit along it: floor((n - 1) * cell / pitch) + 1 for n free
    centre-line cells, pitch = widest track + spacing;
  * terminals -- each pad attaches to the regions round its own halo;
  * crossings -- two nets' chords through a region that interleave round its
    edge. Legal (a crossover) where either net has crossover-contact cells
    (``allow[n][2]``) in the region; else illegal (one connection lost).

``score(M, cell)`` -> {"predicted", "connections", "overflow", "illegal",
"crossovers", "unreachable", "failed": [{"net", "a", "b", "pa", "pb", "why"}],
"hot": [(trouble, (x0, y0, x1, y1))], "regions", "ports", "passes", "ms"} --
router (substrate) coordinates, um.

Bench (2026-11-30, _bench/mesh), PathFinder 15 rounds as the truth:
  * 18 Auto Place outputs per board: Spearman 0.59 (PRE+AMP) / 0.57
    (op_amp); RUDY 0.54 / 0.84, the tries key 0.38 / 0.56, RouteRoom
    -0.16 / 0.69. Best of 3 loses 0.6 / 2.0 connections (tries key 1.6 / 1.8);
  * 25 small random moves of the hand placement per board: ~0.4 / ~0, as RUDY;
  * mean error 3 connections, mostly over-predicting (it misses pin-access
    and detailed-route failures).
So it is off by default (routability.check(mesh=False)) and opt-in for
Auto Place tries (rank="mesh").
"""
import heapq
import math
import time

import numpy as np


def _rects(free, max_side):
    """Greedy maximal rectangles covering ``free`` (bool ny x nx):
    [(j0, i0, j1, i1)] inclusive-exclusive, and the label map."""
    ny, nx = free.shape
    lab = np.full((ny, nx), -1, np.int32)
    rects = []
    avail = free.copy()
    for j in range(ny):
        row = avail[j]
        if not row.any():
            continue
        i = 0
        while i < nx:
            if not avail[j, i]:
                i += 1
                continue
            i1 = i
            while i1 < nx and avail[j, i1] and i1 - i < max_side:
                i1 += 1
            j1 = j + 1
            while j1 < ny and j1 - j < max_side and avail[j1, i:i1].all():
                j1 += 1
            k = len(rects)
            rects.append((j, i, j1, i1))
            lab[j:j1, i:i1] = k
            avail[j:j1, i:i1] = False
            i = i1
    return rects, lab


def build_mesh(M, cell, max_side=20):
    G, P = M["G"], M["P"]
    hard, padnet = M["maps1"][max(M["maps1"])]
    free = (~hard) & (padnet == -1)
    rects, lab = _rects(free, max_side)
    R = len(rects)
    xs, ys = np.asarray(G.xs, float), np.asarray(G.ys, float)
    cen = np.array([((xs[i0] + xs[i1 - 1]) / 2.0, (ys[j0] + ys[j1 - 1]) / 2.0)
                    for j0, i0, j1, i1 in rects]) if R else np.zeros((0, 2))
    width = M["width"]
    pitch = (max(width.values()) if width else 300.0) + M["sp"]
    # ports: shared boundary cells between two regions
    ports = {}                                   # (a, b) -> [n, sx, sy]
    for a_, b_, xa, ya in (
            (lab[:, :-1], lab[:, 1:], (xs[:-1] + xs[1:]) / 2.0, None),
            (lab[:-1, :], lab[1:, :], None, (ys[:-1] + ys[1:]) / 2.0)):
        m = (a_ >= 0) & (b_ >= 0) & (a_ != b_)
        jj, ii = np.nonzero(m)
        A, B = a_[jj, ii], b_[jj, ii]
        if xa is not None:
            px, py = xa[ii], ys[jj]
        else:
            px, py = xs[ii], ya[jj]
        lo, hi = np.minimum(A, B), np.maximum(A, B)
        for a, b, x, y in zip(lo.tolist(), hi.tolist(), px.tolist(), py.tolist()):
            e = ports.setdefault((a, b), [0, 0.0, 0.0])
            e[0] += 1
            e[1] += x
            e[2] += y
    keys = list(ports)
    cap = np.array([int((ports[k][0] - 1) * cell // pitch) + 1 for k in keys], np.int32)
    pxy = np.array([(ports[k][1] / ports[k][0], ports[k][2] / ports[k][0]) for k in keys]) \
        if keys else np.zeros((0, 2))
    adj = [[] for _ in range(R)]
    for p, (a, b) in enumerate(keys):
        adj[a].append((b, p))
        adj[b].append((a, p))
    return {"rects": rects, "lab": lab, "cen": cen, "ports": keys, "cap": cap, "pxy": pxy,
            "adj": adj, "pitch": pitch, "R": R}


def _attach(M, mesh, t, grow):
    """Regions a terminal's track can enter: those inside its halo grown."""
    G = M["G"]
    m, _b = G.cover(t.rect, grow)
    ids = np.unique(mesh["lab"][m])
    return [int(i) for i in ids if i >= 0]


def _ang(c, p):
    return math.atan2(p[1] - c[1], p[0] - c[0])


def _between(a, b, x):
    """x strictly inside the ccw arc a -> b (angles)."""
    tw = 2 * math.pi
    return 1e-9 < (x - a) % tw < (b - a) % tw - 1e-9


def score(M, cell=100.0, passes=20, max_side=20, xo_cost=10.0, mesh=None):
    t0 = time.time()
    G, P = M["G"], M["P"]
    mesh = mesh or build_mesh(M, cell, max_side)
    R, cen, cap, pxy, adj = mesh["R"], mesh["cen"], mesh["cap"], mesh["pxy"], mesh["adj"]
    nP = len(cap)
    pitch = mesh["pitch"]
    shape = (G.ny, G.nx)
    lab = mesh["lab"].ravel()
    # crossover room per (net, region)
    xo_ok = {}
    if M["two_cond"]:
        for n in M["nets"]:
            av = np.flatnonzero(np.asarray(M["allow"][n][2], bool))
            if len(av):
                r_ = lab[av]
                r_ = r_[r_ >= 0]
                cnt = np.bincount(r_, minlength=R) if len(r_) else np.zeros(R, int)
                xo_ok[n] = cnt >= 2
    # connections: MST over each net's groups
    conns = []                                   # (net, src regions, dst regions, src xy, dst xy)
    unreachable = []
    for n in sorted(P.groups):
        groups = P.groups[n]
        if len(groups) < 2:
            continue
        g = pitch + M["width"][n] / 2.0
        reg = [sorted({r for t in gr for r in _attach(M, mesh, t, g)}) for gr in groups]
        pts = [gr[0].centre for gr in groups]
        # Prim MST on straight-line distance
        inT, edges = {0}, []
        while len(inT) < len(pts):
            best = None
            for a in inT:
                for b in range(len(pts)):
                    if b in inT:
                        continue
                    d = math.dist(pts[a], pts[b])
                    if best is None or d < best[0]:
                        best = (d, a, b)
            inT.add(best[2])
            edges.append((best[1], best[2]))
        for a, b in edges:
            if not reg[a] or not reg[b]:
                unreachable.append((n, a, b))
                continue
            conns.append((n, a, b, reg[a], reg[b], pts[a], pts[b]))
    occ = np.zeros(nP, np.int32)
    hist = np.zeros(nP)
    rhist = np.zeros(R)                          # crossing pressure per region
    paths = [None] * len(conns)                  # (regions list, ports list)
    base = np.array([1.0] * nP)
    pres = 0.5

    def astar(ci):
        n, a, b, src, dst, pa, pb = conns[ci]
        dset = set(dst)
        tx, ty = pb
        dist = {}
        prev = {}
        h = []
        for r in src:
            d0 = abs(cen[r][0] - pa[0]) + abs(cen[r][1] - pa[1])
            dist[r] = d0
            prev[r] = (-1, -1)
            heapq.heappush(h, (d0 + abs(cen[r][0] - tx) + abs(cen[r][1] - ty), d0, r))
        while h:
            f, d, r = heapq.heappop(h)
            if d > dist.get(r, 1e30):
                continue
            if r in dset:
                rs, ps = [r], []
                while prev[r][0] >= 0:
                    ps.append(prev[r][1])
                    r = prev[r][0]
                    rs.append(r)
                return rs[::-1], ps[::-1]
            cx, cy = cen[r]
            for s, p in adj[r]:
                over = occ[p] + 1 - cap[p]
                pc = 1.0 + pres * over if over > 0 else 1.0
                step = (abs(cen[s][0] - cx) + abs(cen[s][1] - cy) + 1.0) \
                    * (base[p] + hist[p]) * pc + rhist[s]
                nd = d + step
                if nd < dist.get(s, 1e30):
                    dist[s] = nd
                    prev[s] = (r, p)
                    heapq.heappush(h, (nd + abs(cen[s][0] - tx) + abs(cen[s][1] - ty), nd, s))
        return None

    def crossings():
        """[(region, ci, cj, legal)] -- chords that interleave in a region."""
        per = {}
        for ci, pth in enumerate(paths):
            if not pth:
                continue
            rs, ps = pth
            n, _a, _b, _s, _d, pa, pb = conns[ci]
            for k, r in enumerate(rs):
                ein = pxy[ps[k - 1]] if k > 0 else pa
                eout = pxy[ps[k]] if k < len(ps) else pb
                kin = ("p", ps[k - 1]) if k > 0 else ("t", ci, 0)
                kout = ("p", ps[k]) if k < len(ps) else ("t", ci, 1)
                c = cen[r]
                per.setdefault(r, []).append((ci, n, _ang(c, ein), _ang(c, eout), kin, kout))
        out = []
        for r, lst in per.items():
            if len(lst) < 2:
                continue
            for x in range(len(lst)):
                ci, ni, a1, b1, ki1, ko1 = lst[x]
                for y in range(x + 1, len(lst)):
                    cj, nj, a2, b2, ki2, ko2 = lst[y]
                    if ni == nj:
                        continue
                    if {ki1, ko1} & {ki2, ko2}:
                        continue               # share a port: see the corridor test below
                    if _between(a1, b1, a2) != _between(a1, b1, b2):
                        legal = bool((ni in xo_ok and xo_ok[ni][r]) or
                                     (nj in xo_ok and xo_ok[nj][r]))
                        out.append((r, ci, cj, legal))
        # two nets through the same port(s): a shared corridor. They cross if
        # their order across it is not the same where they leave as where
        # they came in (one comes in on the left and leaves on the right).
        by_port = {}
        for ci, pth in enumerate(paths):
            if pth:
                for p in pth[1]:
                    by_port.setdefault(p, set()).add(ci)
        seen = set()
        for p, users in by_port.items():
            us = sorted(users)
            for x in range(len(us)):
                for y in range(x + 1, len(us)):
                    ci, cj = us[x], us[y]
                    if (ci, cj) in seen or conns[ci][0] == conns[cj][0]:
                        continue
                    seen.add((ci, cj))
                    for hit in _corridors(ci, cj):
                        out.append(hit)
        return out

    def _pts(ci):
        """The path as points: terminal, port midpoints, terminal."""
        rs, ps = paths[ci]
        pa, pb = conns[ci][5], conns[ci][6]
        return [tuple(pa)] + [tuple(pxy[p]) for p in ps] + [tuple(pb)]

    def _corridors(ci, cj):
        Pi, Pj = paths[ci][1], paths[cj][1]
        pos_j = {p: k for k, p in enumerate(Pj)}
        Xi, Xj = _pts(ci), _pts(cj)
        ni, nj = conns[ci][0], conns[cj][0]
        hits = []
        a = 0
        while a < len(Pi):
            if Pi[a] not in pos_j:
                a += 1
                continue
            b = pos_j[Pi[a]]
            step = 0
            if a + 1 < len(Pi):
                if b + 1 < len(Pj) and Pj[b + 1] == Pi[a + 1]:
                    step = 1
                elif b - 1 >= 0 and Pj[b - 1] == Pi[a + 1]:
                    step = -1
            L = 1
            if step:
                while a + L < len(Pi) and 0 <= b + step * L < len(Pj) and \
                        Pj[b + step * L] == Pi[a + L]:
                    L += 1
            # point indices (path points are shifted by 1: 0 is the terminal)
            ia0, ia1 = a + 1, a + L                  # run in i: points ia0..ia1
            if step >= 0:
                jb0, jb1, jprev, jnext = b + 1, b + L, b, b + L + 1
            else:
                jb0, jb1, jprev, jnext = b + 1, b - L + 2, b + 2, b - L + 1
            S, E = Xi[ia0], Xi[ia1]
            ip, inx = Xi[ia0 - 1], Xi[ia1 + 1]
            jp, jnx = Xj[jprev], Xj[jnext]
            if L > 1:
                din = (Xi[ia0 + 1][0] - S[0], Xi[ia0 + 1][1] - S[1])
                dout = (E[0] - Xi[ia1 - 1][0], E[1] - Xi[ia1 - 1][1])
            else:
                din = dout = ((inx[0] + jnx[0] - ip[0] - jp[0]) / 2.0,
                              (inx[1] + jnx[1] - ip[1] - jp[1]) / 2.0)

            def cr(d, o, q):
                return d[0] * (q[1] - o[1]) - d[1] * (q[0] - o[0])
            sin = cr(din, S, jp) - cr(din, S, ip)
            sout = cr(dout, E, jnx) - cr(dout, E, inx)
            if sin * sout < 0:                       # order flipped: they cross
                regs = paths[ci][0][a:a + L + 1]
                legal = any((ni in xo_ok and xo_ok[ni][r]) or (nj in xo_ok and xo_ok[nj][r])
                            for r in regs)
                hits.append((regs[-1], ci, cj, legal))
            a += L
        return hits

    def add(ci, sign):
        for p in paths[ci][1]:
            occ[p] += sign

    order = sorted(range(len(conns)), key=lambda c: math.dist(conns[c][5], conns[c][6]))
    todo = order
    X = []
    it = 0
    for it in range(passes):
        for ci in todo:
            if paths[ci]:
                add(ci, -1)
            paths[ci] = astar(ci)
            if paths[ci]:
                add(ci, +1)
        over = np.maximum(0, occ - cap)
        X = crossings()
        bad_r = {}
        for r, ci, cj, legal in X:
            bad_r[r] = bad_r.get(r, 0.0) + (pitch * xo_cost / 10.0 if legal else 4.0 * pitch * 10)
        if not over.any() and not any(not lg for *_x, lg in X):
            break
        hist += over * 0.5
        for r, v in bad_r.items():
            rhist[r] += v * 0.25
        pres *= 1.5
        # reroute only what touches trouble
        hot_p = set(np.flatnonzero(over).tolist())
        hot_c = {ci for r, ci, cj, lg in X if not lg} | {cj for r, ci, cj, lg in X if not lg}
        todo = [ci for ci in order if paths[ci] is None or ci in hot_c or
                any(p in hot_p for p in paths[ci][1])]
    # failures: unrouted paths, overflow excess, illegal crossings
    why = {ci: "no way through" for ci, p in enumerate(paths) if p is None}
    over = np.maximum(0, occ - cap)
    for p in np.flatnonzero(over).tolist():
        users = [ci for ci, pth in enumerate(paths) if pth and p in pth[1] and ci not in why]
        users.sort(key=lambda c: -len(paths[c][1]))
        need = int(occ[p] - cap[p])
        for ci in users:
            if need <= 0:
                break
            why[ci] = "channel full"
            need -= 1
    illegal = 0
    legal_x = 0
    for r, ci, cj, lg in X:
        if lg:
            legal_x += 1
            continue
        illegal += 1
        if ci in why or cj in why:
            continue
        lose = ci if len(paths[ci][1]) >= len(paths[cj][1]) else cj
        why[lose] = "crossing with no room for a crossover"
    failed = set(why)
    total = len(conns) + len(unreachable)
    hot = []
    rover = {}
    for p in np.flatnonzero(over).tolist():
        a, b = mesh["ports"][p]
        rover[a] = rover.get(a, 0) + int(over[p])
    for r, ci, cj, lg in X:
        if not lg:
            rover[r] = rover.get(r, 0) + 1
    for r, v in sorted(rover.items(), key=lambda kv: -kv[1])[:8]:
        j0, i0, j1, i1 = mesh["rects"][r]
        hot.append((v, (float(G.xs[i0]), float(G.ys[j0]), float(G.xs[i1 - 1]), float(G.ys[j1 - 1]))))
    def tid(n, g):
        return str(P.groups[n][g][0].tid)
    fails = [{"net": conns[c][0], "a": tid(conns[c][0], conns[c][1]), "b": tid(conns[c][0], conns[c][2]),
              "pa": conns[c][5], "pb": conns[c][6], "why": why[c]} for c in sorted(failed)]
    for n, a, b in unreachable:
        fails.append({"net": n, "a": tid(n, a), "b": tid(n, b), "pa": P.groups[n][a][0].centre,
                      "pb": P.groups[n][b][0].centre, "why": "pad has no way out"})
    return {"predicted": total - len(failed) - len(unreachable), "connections": total,
            "overflow": int(over.sum()), "illegal": illegal, "crossovers": legal_x,
            "unreachable": len(unreachable), "regions": R, "ports": nP,
            "failed": fails, "hot": hot,
            "passes": it + 1, "ms": int(1000 * (time.time() - t0))}

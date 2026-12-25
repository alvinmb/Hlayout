# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""The planar router's path search, compiled by Numba when it is there (the
installers include it; from source, ``pip install numba``): 10 to 20 times
faster, which Place and Route turns into that many more moves. Without
Numba -- or if it won't load -- planar_router uses SciPy's Dijkstra; the
rules and the prices are the same."""
import os
import sys

import numpy as np


def _cache_dir():
    """In the packaged app the compiled search is kept with HLayout's other
    per-user files: a portable copy then leaves nothing on the PC. (From
    source Numba keeps it in __pycache__.)"""
    from ..userdir import user_dir
    if getattr(sys, "frozen", False) and not os.environ.get("NUMBA_CACHE_DIR"):
        d = os.path.join(user_dir(), "numba_cache")
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            return
        os.environ["NUMBA_CACHE_DIR"] = d


try:
    _cache_dir()                       # before Numba reads its settings
    from numba import njit as _njit
    AVAILABLE = True
except Exception:                      # not there, or a broken install
    AVAILABLE = False


def njit(**kw):
    """numba.njit, or nothing without Numba. Where no cache can be kept (a
    read-only folder) it compiles afresh each start."""
    def deco(f):
        if not AVAILABLE:
            return f
        if getattr(sys, "frozen", False) and os.path.exists(__file__):
            # PyInstaller cuts the path in the code down to a relative one;
            # Numba uses its cache folder only for a source file it can find
            # (packaging/hlayout.spec ships this one)
            f.__code__ = f.__code__.replace(co_filename=os.path.abspath(__file__))
        try:
            return _njit(**kw)(f)
        except RuntimeError:
            kw.pop("cache", None)
            return _njit(**kw)(f)
    return deco


@njit(cache=True)
def _push(hk, hv, m, key, val):
    i = m
    while i > 0:
        p = (i - 1) >> 1
        if hk[p] <= key:
            break
        hk[i] = hk[p]
        hv[i] = hv[p]
        i = p
    hk[i] = key
    hv[i] = val
    return m + 1


@njit(cache=True)
def _pop(hk, hv, m):
    m -= 1
    key, val = hk[m], hv[m]
    i = 0
    while True:
        c = 2 * i + 1
        if c >= m:
            break
        if c + 1 < m and hk[c + 1] < hk[c]:
            c += 1
        if hk[c] >= key:
            break
        hk[i] = hk[c]
        hv[i] = hv[c]
        i = c
    hk[i] = key
    hv[i] = val
    return m


@njit(cache=True)
def search(nx, ny, cell, cost, crossed, airc, noland, goal, src, box, bend, jcost, lo, hi,
           dist, pred, seen, stamp, hk, hv):
    """A* from the cells ``src`` to the nearest cell with ``goal`` set.
    States are (cell, plane): 0 = running along x, 1 = along y. ``box``: the
    goals' bounding box (cell indices). ``cost`` / ``airc``: the price on
    top of the length per cell entered / flown over (inf = never);
    ``noland``: nonzero where no jumper may land.
    ``lo``..``hi``: jumper lengths in cells (hi < lo: none). -> (goal state
    or -1, its cost); ``pred`` leads back to the start. ``dist`` / ``pred``
    are valid where ``seen`` == ``stamp``, so nothing needs clearing."""
    n = nx * ny
    m = 0
    cap = hk.shape[0]
    bx0, by0, bx1, by1 = box
    for s in src:
        i, j = s % nx, s // nx
        h = (max(0, bx0 - i, i - bx1) + max(0, by0 - j, j - by1)) * cell
        for pl in (0, 1):
            u = s + pl * n
            dist[u] = 0.0
            pred[u] = -1
            seen[u] = stamp
            m = _push(hk, hv, m, h, u)
    while m > 0:
        f, u = hk[0], hv[0]
        m = _pop(hk, hv, m)
        s = u % n
        pl = u // n
        i, j = s % nx, s // nx
        g = dist[u]
        if f > g + (max(0, bx0 - i, i - bx1) + max(0, by0 - j, j - by1)) * cell + 1e-6:
            continue                                   # an older, dearer entry
        if goal[s]:
            return u, g
        if m + 8 + 4 * max(0, hi - lo + 1) >= cap:
            return -2, 0.0
        # turn
        v = u + n if pl == 0 else u - n
        d = g + bend
        if seen[v] != stamp or d < dist[v] - 1e-9:
            dist[v] = d
            pred[v] = u
            seen[v] = stamp
            m = _push(hk, hv, m, d + (max(0, bx0 - i, i - bx1) + max(0, by0 - j, j - by1)) * cell, v)
        for sg in (1, -1):
            di, dj = (sg, 0) if pl == 0 else (0, sg)
            i2, j2 = i + di, j + dj
            if 0 <= i2 < nx and 0 <= j2 < ny:
                t = j2 * nx + i2
                if cost[t] != np.inf:
                    d = g + cell * (1.0 + cost[t])
                    v = t + pl * n
                    if seen[v] != stamp or d < dist[v] - 1e-9:
                        dist[v] = d
                        pred[v] = u
                        seen[v] = stamp
                        m = _push(hk, hv, m, d + (max(0, bx0 - i2, i2 - bx1) +
                                                  max(0, by0 - j2, j2 - by1)) * cell, v)
            if hi < lo or airc[s] == np.inf or noland[s]:
                continue
            over = False
            air = airc[s]
            for L in range(1, hi + 1):
                i2, j2 = i + di * L, j + dj * L
                if not (0 <= i2 < nx and 0 <= j2 < ny):
                    break
                t = j2 * nx + i2
                if airc[t] == np.inf:
                    break
                air += airc[t]
                if L >= lo and over and cost[t] != np.inf and not noland[t]:
                    d = g + jcost + cell * (L + air + cost[t])
                    v = t + pl * n
                    if seen[v] != stamp or d < dist[v] - 1e-9:
                        dist[v] = d
                        pred[v] = u
                        seen[v] = stamp
                        m = _push(hk, hv, m, d + (max(0, bx0 - i2, i2 - bx1) +
                                                  max(0, by0 - j2, j2 - by1)) * cell, v)
                if crossed[t]:
                    over = True
    return -1, 0.0

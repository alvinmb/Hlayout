# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Join track segments: the routers lay a connection as several short
Paths end to end. Where two tracks of the same layer, width, cap and
datatype end at one point -- or within half a track width of each other,
as the router's pieces often do (a 4 um gap, a 60 um overshoot at a
corner, a 30 um side step) -- they become one Path, up to the 200-point
limit, so the run can be edited as one trace later.

At the joint the two ends become one corner: the same point, the corner
where the two legs' lines cross, or (legs side by side) a short step
between them. A joint is left alone where:
  * a third track end is there too (a branch: which two would be arbitrary);
  * the two pieces belong to different interactive routes, or one is
    locked or was drawn by the last Autoroute and the other not (rip-up,
    Unroute and push and shove find routes by their shapes);
  * the joined track would come nearer other nets' copper than the
    clearance (a mitred corner the router split into two round-ended legs
    for that reason -- hybridroute.split_tight_corners), or would no
    longer touch something one of the pieces touched.

Interactive-route locks and route records, and the Autoroute "added" list,
follow the joined shapes."""
import json
import math
from typing import Dict, Optional

from ..core.shapes import Path, MAX_PATH_POINTS


def _key(p):
    return (int(round(p[0])), int(round(p[1])))


def _sig(sh):
    return (int(sh.layer), *(int(round(v)) for v in sh.bbox()))


def _clean(pts):
    """Drop repeated points and straight-through middle points."""
    out = []
    for p in pts:
        if out and out[-1] == p:
            continue
        out.append(p)
    i = 1
    while i < len(out) - 1:
        (ax, ay), (bx, by), (cx, cy) = out[i - 1], out[i], out[i + 1]
        cross = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        dot = (bx - ax) * (cx - bx) + (by - ay) * (cy - by)
        if cross == 0 and dot > 0:
            del out[i]
        else:
            i += 1
    return out


def join_pts(pa, pb, tol):
    """``pa`` (ending at the joint) and ``pb`` (starting there) as one
    point list, or None when their ends are more than ``tol`` apart."""
    A, B = pa[-1], pb[0]
    d = math.hypot(B[0] - A[0], B[1] - A[1])
    if d > tol:
        return None
    if d == 0:
        return _clean(pa + pb[1:])
    if len(pa) < 2 or len(pb) < 2:
        return _clean(pa + pb)
    ux, uy = A[0] - pa[-2][0], A[1] - pa[-2][1]
    vx, vy = pb[1][0] - B[0], pb[1][1] - B[1]
    lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
    if lu == 0 or lv == 0:
        return _clean(pa + pb)
    cross = ux * vy - uy * vx
    if abs(cross) <= 0.01 * lu * lv:
        # parallel legs: in line -> straight on; side by side -> a step
        off = abs((B[0] - A[0]) * uy - (B[1] - A[1]) * ux) / lu
        if off <= 1.0:
            return _clean(pa[:-1] + pb)
        return _clean(pa + pb)
    # the corner where the two legs' lines cross
    t = ((B[0] - A[0]) * vy - (B[1] - A[1]) * vx) / cross
    J = (A[0] + ux * t, A[1] + uy * t)
    if math.hypot(J[0] - A[0], J[1] - A[1]) <= tol and \
            math.hypot(J[0] - B[0], J[1] - B[1]) <= tol:
        return _clean(pa[:-1] + [_key(J)] + pb[1:])
    return _clean(pa + pb)


def join_tracks(session, cell_name: Optional[str] = None, only=None,
                clearance: Optional[float] = None, update_meta: bool = True) -> dict:
    """Join end-to-end track segments in ``cell_name`` (no undo step of its
    own: the caller's, or wrap it in session._batch()). ``only``: a set of
    shape signatures -- join among those shapes only. Returns {"joined"
    (joints taken out), "before", "after" (track count), "sig_map" {old
    sig: new sig}}."""
    from ..core.maskops import shape_to_shapely
    name = cell_name or session.current_cell_name
    cell = session.library.get_cell(name)
    none = lambda n: {"joined": 0, "before": n, "after": n, "sig_map": {}}
    try:
        la, lb = session._route_layers()
    except Exception:
        return none(0)
    layers = {l for l in (la, lb) if l is not None}
    if clearance is None:
        try:
            clearance = float(session._rules_with_drc(session.freerouting_rules())
                              .get("clearance", 150) or 150)
        except Exception:
            clearance = 150.0

    from . import iroute as IR
    from . import hybridroute as H
    LK, RK, AK = IR.LOCK_KEY, IR.ROUTES_KEY, H.ADDED_KEY

    def load(k):
        try:
            return json.loads(session.library.tech_params.get(k) or "{}")
        except (ValueError, TypeError):
            return {}
    T = lambda s: tuple(int(v) for v in s)
    locked = {T(s) for s in (load(LK).get(name) or [])}
    rid_of = {}
    for rid, r in (load(RK).get(name) or {}).items():
        for s in r.get("sigs") or []:
            rid_of[T(s)] = rid
    added = {T(s) for s in (load(AK).get(name) or [])}

    tracks = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer in layers
              and len(sh.points) >= 2 and not getattr(sh, "pin", "")]
    cand = [sh for sh in tracks if only is None or _sig(sh) in only]
    if len(cand) < 2:
        return none(len(tracks))

    def group(sh):
        s = _sig(sh)
        cap = getattr(sh.cap, "value", sh.cap)
        return (sh.layer, int(sh.width), cap, int(getattr(sh, "datatype", 0)),
                rid_of.get(s), s in locked, s in added)
    gkey = {id(sh): group(sh) for sh in cand}
    cand_ids = {id(sh) for sh in cand}
    pts_of = {id(sh): [_key(p) for p in sh.points] for sh in tracks}

    # every track end (all tracks: a third end near a joint is a branch),
    # bucketed for the near-neighbour search
    G = 200.0
    grid: Dict[tuple, list] = {}
    allends = []
    for sh in tracks:
        for e in (0, -1):
            p = pts_of[id(sh)][e]
            rec = (sh, e, p)
            allends.append(rec)
            grid.setdefault((sh.layer, int(p[0] // G), int(p[1] // G)), []).append(rec)

    def near(sh, p, tol):
        gx, gy = int(p[0] // G), int(p[1] // G)
        r = int(tol // G) + 1
        out = []
        for i in range(gx - r, gx + r + 1):
            for j in range(gy - r, gy + r + 1):
                for rec in grid.get((sh.layer, i, j), ()):
                    q = rec[2]
                    if math.hypot(q[0] - p[0], q[1] - p[1]) <= tol:
                        out.append(rec)
        return out

    geoms = {}

    def geom(sh):
        g = geoms.get(id(sh))
        if g is None:
            g = geoms[id(sh)] = shape_to_shapely(sh)
        return g
    layer_geoms = {}

    def on_layer(lay):
        if lay not in layer_geoms:
            lst = []
            for sh in cell.shapes:
                if getattr(sh, "layer", None) != lay:
                    continue
                try:
                    g = geom(sh)
                except Exception:
                    continue
                if g is not None and not g.is_empty:
                    lst.append((sh, g))
            layer_geoms[lay] = lst
        return layer_geoms[lay]

    def oriented(sh, e_at_joint, leading):
        """sh's points with the joint end last (leading) or first."""
        p = pts_of[id(sh)]
        if leading:
            return p if e_at_joint == -1 else p[::-1]
        return p if e_at_joint == 0 else p[::-1]

    def joint_ok(a, ea, b, eb, tol):
        pa, pb = oriented(a, ea, True), oriented(b, eb, False)
        m = join_pts(pa, pb, tol)
        if m is None or len(m) < 2:
            return False
        try:
            M = shape_to_shapely(Path(a.layer, m, a.width, a.cap, getattr(a, "datatype", 0)))
        except Exception:
            return False
        U = geom(a).union(geom(b))
        extra = M.difference(U)
        for sh, g in on_layer(a.layer):
            if sh is a or sh is b:
                continue
            if g.distance(U) <= 1.0:
                if g.distance(M) > 1.0:
                    return False              # the joined track lets go of it
                continue                      # touches the track: its own net
            if extra.area >= 1.0 and g.distance(extra) < clearance - 1e-6:
                return False                  # new copper too near another net
        return True

    link = {}                                 # (id, end) -> (other shape, other end, tol)
    for sh, e, p in allends:
        if id(sh) not in cand_ids or (id(sh), e) in link:
            continue
        tol = sh.width / 2.0
        nb = [r for r in near(sh, p, tol) if r[0] is not sh or r[1] != e]
        if len(nb) != 1:
            continue
        o, oe, q = nb[0]
        if o is sh or id(o) not in cand_ids or gkey[id(o)] != gkey[id(sh)]:
            continue
        back = [r for r in near(o, q, tol) if r[0] is not o or r[1] != oe]
        if len(back) != 1 or back[0][0] is not sh:
            continue
        if not joint_ok(sh, e, o, oe, tol):
            continue
        link[(id(sh), e)] = (o, oe, tol)
        link[(id(o), oe)] = (sh, e, tol)
    if not link:
        return none(len(tracks))

    def other(e):
        return -1 if e == 0 else 0

    used = set()
    chains = []

    def walk(start, rev):
        """Chain from ``start`` (laid reversed if ``rev``, so its free end
        leads), following joints until a free end, the point limit or a
        loop."""
        pts = pts_of[id(start)][::-1] if rev else list(pts_of[id(start)])
        members = [start]
        used.add(id(start))
        cur, ce = start, (0 if rev else -1)
        while (id(cur), ce) in link:
            nxt, ne, tol = link[(id(cur), ce)]
            if id(nxt) in used:
                break                          # a loop: stop here
            merged = join_pts(pts, oriented(nxt, ne, False), tol)
            if merged is None or len(merged) > MAX_PATH_POINTS:
                break
            pts = merged
            members.append(nxt)
            used.add(id(nxt))
            cur, ce = nxt, other(ne)
        return members, pts

    # start at free ends first, so a chain is one Path from end to end
    order = sorted(cand, key=lambda sh: ((id(sh), 0) in link) and ((id(sh), -1) in link))
    for sh in order:
        if id(sh) in used:
            continue
        rev = (id(sh), 0) in link and (id(sh), -1) not in link
        members, pts = walk(sh, rev)
        if len(members) > 1 and len(pts) >= 2:
            chains.append((members, pts))
    if not chains:
        return none(len(tracks))

    gone, sig_map, new_shapes = set(), {}, []
    for members, pts in chains:
        m0 = members[0]
        np_ = Path(m0.layer, pts, m0.width, m0.cap, getattr(m0, "datatype", 0))
        ns = _sig(np_)
        for m in members:
            gone.add(id(m))
            sig_map[_sig(m)] = ns
        new_shapes.append(np_)
    joined = sum(len(m) - 1 for m, _p in chains)
    cell.shapes[:] = [sh for sh in cell.shapes if id(sh) not in gone] + new_shapes

    if update_meta and sig_map:
        lib = session.library
        remap = lambda lst: [list(x) for x in sorted({sig_map.get(T(s), T(s)) for s in lst})]
        d = load(LK)
        if name in d:
            d[name] = remap(d[name])
            lib.tech_params[LK] = json.dumps(d)
        d = load(RK)
        if name in d:
            for r in d[name].values():
                r["sigs"] = remap(r.get("sigs") or [])
            lib.tech_params[RK] = json.dumps(d)
        d = load(AK)
        if name in d:
            d[name] = remap(d[name])
            lib.tech_params[AK] = json.dumps(d)
    return {"joined": joined, "before": len(tracks),
            "after": len(tracks) - joined, "sig_map": sig_map}

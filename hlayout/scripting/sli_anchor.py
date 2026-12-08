# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where an SLI meets the copper, chosen by hand.

An SLI joins two copper islands of a net between their nearest points.
That is often not where the route should go -- it may run diagonally
across a die or another net's track. Edit > Move SLI End: pick an SLI's
end and put it anywhere else on the same island (the same track, pad or
finger group); the SLI is drawn from there, and Interactive Route starts
the route there.

The chosen points (anchors) are kept per cell and net in the design
(tech_params["sli_anchors"]) and travel with it. An anchor that no longer
lies on its net's copper (the track was moved or ripped up) is ignored.
"""
import json
import math
from typing import Dict, List, Optional, Tuple

from ..core.errors import LayoutError

KEY = "sli_anchors"


def _load(library) -> dict:
    try:
        return json.loads(library.tech_params.get(KEY) or "{}")
    except (ValueError, TypeError):
        return {}


def _save(library, d) -> None:
    d = {c: {n: pts for n, pts in nets.items() if pts} for c, nets in d.items()}
    d = {c: nets for c, nets in d.items() if nets}
    if d:
        library.tech_params[KEY] = json.dumps(d)
    else:
        library.tech_params.pop(KEY, None)


def anchors(session, cell_name: Optional[str] = None) -> Dict[str, List[Tuple[float, float]]]:
    """{net: [(x, y)]} -- the SLI ends chosen by hand in the cell."""
    name = cell_name or session.current_cell_name
    raw = _load(session.library).get(name) or {}
    return {n: [(float(p[0]), float(p[1])) for p in pts] for n, pts in raw.items()}


def move_end(session, at, to, cell_name: Optional[str] = None, tol: float = 100.0) -> dict:
    """Move the SLI end nearest ``at`` (within ``tol``) to ``to`` -- a point
    on the same copper island. One undo step. Returns {"net", "from",
    "to"}. Raises LayoutError when no SLI end is near ``at``, the end is a
    pad on its own (no copper to choose a point on), or ``to`` is not on
    that island."""
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    data = session.sli(cell_name=name)
    best = None
    for n in data.get("nets") or []:
        for x0, y0, x1, y1 in n.get("segments") or []:
            for e in ((x0, y0), (x1, y1)):
                d = math.hypot(e[0] - at[0], e[1] - at[1])
                if d <= tol and (best is None or d < best[0]):
                    best = (d, n["net"], e)
    if best is None:
        raise LayoutError("no SLI end there -- click on the end of an SLI")
    _d, net, end = best
    tr = session.net_tracer(cell_name=name)
    ne = tr.node_at(end[0], end[1], tol=50.0)
    if ne is None:
        raise LayoutError(f"that end of the {net} SLI is a pad on its own -- there is no "
                          "copper there to choose another point on")
    nt = tr.node_at(float(to[0]), float(to[1]), tol=2.0)
    if nt is None or tr.dsu.find(nt) != tr.dsu.find(ne):
        raise LayoutError(f"put the {net} SLI's end on the copper it starts from (the same "
                          "track, pad or finger), not elsewhere")
    root = tr.dsu.find(ne)
    to_ = (int(round(float(to[0]))), int(round(float(to[1]))))
    d = _load(session.library)
    pts = (d.setdefault(name, {})).get(net) or []
    keep = []
    for p in pts:
        j = tr.node_at(float(p[0]), float(p[1]), tol=2.0)
        if j is None or tr.dsu.find(j) != root:
            keep.append(p)                         # an anchor on another island stays
    keep.append(list(to_))
    with session._batch():
        d[name][net] = keep
        _save(session.library, d)
    session._notify()
    return {"net": net, "from": (round(end[0]), round(end[1])), "to": to_}


def clear(session, cell_name: Optional[str] = None, net: Optional[str] = None) -> int:
    """Forget the SLI ends chosen by hand (one net's, or all in the cell).
    One undo step. Returns how many were dropped."""
    name = cell_name or session.current_cell_name
    d = _load(session.library)
    nets = d.get(name) or {}
    if net is None:
        n = sum(len(v) for v in nets.values())
        d.pop(name, None)
    else:
        n = len(nets.pop(net, []) or [])
    if n:
        with session._batch():
            _save(session.library, d)
        session._notify()
    return n

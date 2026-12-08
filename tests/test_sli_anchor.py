# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Edit > Move SLI End: an SLI's end put somewhere else on the same copper;
the SLI is drawn from there and Interactive Route starts the route there."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.errors import LayoutError
from hlayout.io.techfile import (load_dielectric_rules, load_route_rules,
                                 save_dielectric_rules, save_route_rules)
from hlayout.scripting import Session


def _board():
    """Net A: pad 1 with a track along y = 2 mm to x = 6 mm; pad 2 up at
    (9, 8) mm with a stub. The SLI joins the nearest points."""
    s = Session.new("ANC")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    dr = load_dielectric_rules(s.library)
    dr["layer"] = 4
    save_dielectric_rules(s.library, dr)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.rect(3, 300, 1700, 900, 2300, pin="1")
    s.rect(3, 8700, 7700, 9300, 8300, pin="2")
    s.set_net_names({"IO.1": "A", "IO.2": "A"})
    s.path(3, [(600, 2000), (6000, 2000)], 300)
    return s


def _seg(s):
    d = s.sli(cell_name="TOP")
    n = [x for x in d["nets"] if x["net"] == "A"]
    assert len(n) == 1 and len(n[0]["segments"]) == 1
    return n[0]["segments"][0]


def test_the_sli_end_moves_along_its_track_and_the_route_starts_there():
    s = _board()
    x0, y0, x1, y1 = _seg(s)
    end = (x0, y0) if abs(y0 - 2000) < 200 else (x1, y1)
    assert end[0] > 5000                                  # nearest: the track's end
    r = s.move_sli_end(end, (3000, 2000))
    assert r["net"] == "A" and r["to"] == (3000, 2000)
    x0, y0, x1, y1 = _seg(s)
    assert (3000, 2000) in {(round(x0), round(y0)), (round(x1), round(y1))}
    sl = [x for x in s.iroute_slis() if x["net"] == "A"][0]
    p = s.iroute_plan(sli=(sl["a"][0], sl["a"][1], sl["b"][0], sl["b"][1]), mode="xover")
    assert p["ok"], p.get("reason")
    pts = [q for t in p["preview"] if t["kind"] == "track" for q in t["points"]]
    assert any(abs(x - 3000) <= 100 and abs(y - 2000) <= 100 for x, y in pts)
    s.undo()
    x0, y0, x1, y1 = _seg(s)
    assert max(x0, x1) > 5000                             # back to the nearest point


def test_the_end_must_stay_on_its_own_copper():
    s = _board()
    x0, y0, x1, y1 = _seg(s)
    end = (x0, y0) if abs(y0 - 2000) < 200 else (x1, y1)
    with pytest.raises(LayoutError, match="same track"):
        s.move_sli_end(end, (3000, 5000))                 # bare board
    with pytest.raises(LayoutError, match="no SLI end"):
        s.move_sli_end((3000, 6000), (3000, 2000))


def test_reset_sli_ends():
    s = _board()
    x0, y0, x1, y1 = _seg(s)
    end = (x0, y0) if abs(y0 - 2000) < 200 else (x1, y1)
    s.move_sli_end(end, (3000, 2000))
    assert s.clear_sli_ends() == 1
    x0, y0, x1, y1 = _seg(s)
    assert max(x0, x1) > 5000


def test_the_edit_menu_tool_moves_an_sli_end():
    import types
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    s0 = _board()
    try:
        app = App(s0.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        app.session.current_cell_name = "TOP"
        app.canvas.cell_name = "TOP"
        app.update()
        app.canvas.fit_view()
        app.canvas.recalc_sli()
        app.update()
        x0, y0, x1, y1 = _seg(app.session)
        end = (x0, y0) if abs(y0 - 2000) < 200 else (x1, y1)
        app.canvas.start_move_sli()
        ev = lambda p: types.SimpleNamespace(x=app.canvas.to_px(*p)[0], y=app.canvas.to_px(*p)[1])
        app.canvas._on_click(ev(end))
        app.canvas._on_click(ev((3000, 2000)))
        x0, y0, x1, y1 = _seg(app.session)
        assert any(abs(x - 3000) <= 60 and abs(y - 2000) <= 60 for x, y in ((x0, y0), (x1, y1)))
    finally:
        app.destroy()

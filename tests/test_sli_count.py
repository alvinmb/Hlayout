# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tools > Count SLIs: every SLI left, one row each, shortest first;
picking one picks it out on the canvas and zooms to it."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

tk = pytest.importorskip("tkinter")


def _app():
    from hlayout.gui.app import App
    from hlayout.core import Library
    from hlayout.io.techfile import load_route_rules, save_net_names, save_route_rules
    try:
        lib = Library("SLIC")
        top = lib.new_cell("TOP")
        rr = load_route_rules(lib); rr["layer_a"] = 3; rr["layer_b"] = 5
        save_route_rules(lib, rr)
        # A: routed; B: one 1 mm gap; C: three pads 30 mm apart (2 SLIs)
        top.add_rectangle(3, -200, -200, 200, 200, pin="1")
        top.add_rectangle(3, 19800, -200, 20200, 200, pin="2")
        top.add_path(3, [(0, 0), (20000, 0)], 200)
        top.add_rectangle(3, 40000, 40000, 40400, 40400, pin="3")
        top.add_rectangle(3, 41400, 40000, 41800, 40400, pin="4")
        for i, (x, y) in enumerate([(0, 60000), (30000, 60000), (60000, 60000)]):
            top.add_rectangle(3, x - 200, y - 200, x + 200, y + 200, pin=str(5 + i))
        save_net_names(lib, {"IO.1": "A", "IO.2": "A", "IO.3": "B", "IO.4": "B",
                             "IO.5": "C", "IO.6": "C", "IO.7": "C"})
        app = App(lib)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    app.update()
    app.canvas.fit_view()
    return app


def test_count_slis_lists_every_sli_shortest_first_and_goes_to_it():
    app = _app()
    try:
        win = app.count_slis()
        assert win.head_var.get() == "3 SLIs left to route, on 2 nets"
        assert [r["net"] for r in win.rows] == ["B", "C", "C"]     # shortest first
        assert win.rows[0]["length"] == pytest.approx(1400, abs=500)
        cv = app.canvas
        before = cv.scale
        r = win.select(0)
        assert r["net"] == "B" and cv.sli_focus == "B" and cv.show_sli
        assert cv.sli_focus_seg is not None and cv._same_sli(cv.sli_focus_seg, r["seg"])
        assert cv.scale > before * 5                                 # zoomed in on it
        x0, y0, x1, y1 = r["seg"]
        w, h = cv.winfo_width(), cv.winfo_height()
        for x, y in ((x0, y0), (x1, y1)):
            px, py = cv.to_px(x, y)
            assert 0 < px < w and 0 < py < h                         # both ends in view
        app.update()
        assert cv.find_withtag("sli")
        # one SLI of a two-SLI net: only it is picked out
        r2 = win.step(1)
        assert r2["net"] == "C" and cv._same_sli(cv.sli_focus_seg, r2["seg"])
        assert win.step(1)["seg"] != r2["seg"]
        assert win.step(1)["net"] == "B"                             # wraps round
        win.sort_by("length")                                        # longest first
        assert win.rows[int(win.tree.get_children()[0])]["net"] == "C"
        assert app.count_slis() is win                               # one window
        win.close()
        assert cv.sli_focus is None and cv.sli_focus_seg is None
    finally:
        app.destroy()


def test_sli_rows_skip_no_connect_nets():
    from hlayout.gui.sli_count_window import sli_rows
    d = {"nets": [{"net": "unconnected-(J1-Pin_3)", "segments": [(0, 0, 10, 0)]},
                  {"net": "~", "segments": [(0, 0, 5, 0)]},
                  {"net": "X", "segments": [(0, 0, 0, 30), (0, 0, 0, 20)]}]}
    rows = sli_rows(d)
    assert [r["length"] for r in rows] == [20, 30] and {r["net"] for r in rows} == {"X"}

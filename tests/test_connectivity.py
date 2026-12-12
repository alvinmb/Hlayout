# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""One connectivity model for SLIs, shorts, Highlight Net and the bond
checks: the net tracer. Wire-bond jumpers join copper, a pin is on the
copper the tracer puts it on (never on copper that merely lies near it),
shorts say where the nets meet, and a die bond knocked off its pad is a
fault."""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.shapes import Path
from hlayout.io.techfile import load_route_rules, save_bond_rules, save_route_rules
from hlayout.scripting import Session


def _board():
    """12 x 10 mm, two conductors (3, 5), bond layer 59, die pads on 58,
    a die U1 with pads 1 and 2 at (5000, 5000) / (5260, 5000)."""
    s = Session.new("CONN")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    save_bond_rules(s.library, {"layer": 59, "width": 25, "pad": 75, "min_length": 300,
                                "max_length": 4000, "die_pad_layers": [58]})
    die = s.library.new_cell("DIE")
    die.add_rectangle(58, -50, -50, 50, 50, pin="1")
    die.add_rectangle(58, 210, -50, 310, 50, pin="2")
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.sref("DIE", (5000, 5000))
    s.cell.srefs[-1].label = "U1"
    return s


def test_a_jumper_bond_joins_the_copper_at_its_ends():
    s = _board()
    s.rect(3, 300, 4700, 900, 5300, pin="A1")
    s.rect(3, 11100, 4700, 11700, 5300, pin="A2")
    s.set_net_names({"IO.A1": "A", "IO.A2": "A"})
    s.path(3, [(600, 5000), (3000, 5000)], 300)
    s.path(3, [(9000, 5000), (11400, 5000)], 300)
    s.path(59, [(3000, 5000), (9000, 5000)], 25)          # the jumper
    tr = s.net_tracer(cell_name="TOP")
    assert "IO.A2" in tr.trace_point(600, 5000).pins
    d = s.sli(cell_name="TOP")
    assert not [n for n in d["nets"] if n["net"] == "A"]  # routed: no SLI


def test_a_jumper_between_two_nets_is_a_short_and_says_where():
    s = _board()
    s.rect(3, 300, 4700, 900, 5300, pin="A1")
    s.rect(3, 11100, 4700, 11700, 5300, pin="B1")
    s.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    s.path(3, [(600, 5000), (3000, 5000)], 300)
    s.path(3, [(9000, 5000), (11400, 5000)], 300)
    s.path(59, [(3000, 5000), (9000, 5000)], 25)
    sh = s.find_shorts(cell_name="TOP")
    assert [x["nets"] for x in sh] == [["A", "B"]]
    assert any(w["how"] == "jumper" for w in sh[0]["where"])


def test_a_short_says_where_two_tracks_touch():
    s = _board()
    s.rect(3, 300, 4700, 900, 5300, pin="A1")
    s.rect(3, 5700, 8700, 6300, 9300, pin="B1")
    s.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    s.path(3, [(600, 5000), (8000, 5000)], 300)
    s.path(3, [(6000, 9000), (6000, 5000)], 300)          # ends on A's track
    sh = s.find_shorts(cell_name="TOP")
    assert len(sh) == 1
    assert any(abs(x - 6000) <= 200 and abs(y - 5000) <= 200 for x, y in sh[0]["at"])


def test_a_bond_landing_beside_a_track_keeps_its_sli():
    """The bond lands 40 um off the end of its net's track, on bare board:
    it connects nothing, so the SLI stays (it used to vanish -- a landing
    within 50 um of copper counted as on it)."""
    s = _board()
    s.rect(3, 300, 6700, 900, 7300, pin="A1")
    s.set_net_names({"IO.A1": "A", "U1.1": "A"})
    s.path(3, [(600, 7000), (3000, 7000)], 300, cap="flush")
    s.path(59, [(5000, 5000), (3040, 7000)], 25)
    d = s.sli(cell_name="TOP")
    assert [n for n in d["nets"] if n["net"] == "A"]
    s.cell.add_circle(3, (3040, 7000), 75, segments=32)    # a finger: now it lands
    d = s.sli(cell_name="TOP")
    assert not [n for n in d["nets"] if n["net"] == "A"]


def test_a_die_bond_knocked_off_its_pad_is_a_fault():
    from hlayout.scripting.fanout import bond_faults
    s = _board()
    s.cell.add_circle(3, (3000, 7000), 75, segments=32)
    s.path(59, [(4800, 5100), (2800, 7100)], 25)          # whole bond moved (-200, +100)
    f = bond_faults(s, "TOP")
    assert [(x["die"], x["pin"]) for x in f] == [("U1", "1")]
    assert "off" in f[0]["why"]


def _app_with_die_bond():
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    try:
        app = App(_board().library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    s = app.session
    s.use_cell("TOP") if hasattr(s, "use_cell") else None
    app.canvas.cell_name = "TOP"
    s.current_cell_name = "TOP"
    s.cell.add_circle(3, (3000, 7000), 75, segments=32)          # its finger
    s.wire_bond([(5000, 5000), (3000, 7000)], cell_name="TOP")
    app.update()
    app.canvas.fit_view()
    app.update()
    app.mode_var.set("select")
    app._on_mode_change()
    return app, s


def _bond(s):
    return [sh for sh in s.cell.shapes if isinstance(sh, Path) and sh.layer == 59][0]


def test_arrow_on_a_die_bond_wire_moves_its_substrate_end_never_the_die_end():
    app, s = _app_with_die_bond()
    try:
        b = _bond(s)
        app.canvas.selected = ("shape", b)
        app.canvas.nudge_selected(-200, 100)
        pts = sorted(tuple(p) for p in _bond(s).points)
        assert (5000, 5000) in pts                       # still on its die pad
        assert (2800, 7100) in pts                       # the substrate end moved...
        from hlayout.scripting.fanout import bond_faults
        assert bond_faults(s, "TOP") == []               # ...with its finger
    finally:
        app.destroy()


def test_a_group_move_never_pulls_a_bond_off_its_die():
    """A window selection holding a bond wire and its finger but not the
    die: the finger moves and takes the bond's end; the die end stays."""
    app, s = _app_with_die_bond()
    try:
        b = _bond(s)
        fing = [sh for sh in s.cell.shapes if sh.layer == 3][0]
        discs = [sh for sh in s.cell.shapes if sh.layer == 59 and sh is not b]
        app.canvas.selected = None
        app.canvas.selected_multi = [("shape", b), ("shape", fing)] + [("shape", d) for d in discs]
        app.canvas.nudge_selected(0, 300)
        pts = sorted(tuple(p) for p in _bond(s).points)
        assert (5000, 5000) in pts and (3000, 7300) in pts
    finally:
        app.destroy()


def test_a_track_that_doubles_back_grows_no_spike():
    """A hairpin in a track (up 0.3 mm, then back down) used to stroke into
    a mitre spike 0.75 mm long -- copper not drawn, which shorted to the
    track above. Corners are round, as printed (round Gerber aperture) and
    drawn."""
    from hlayout.core.maskops import shape_to_shapely
    from hlayout.core.shapes import Path as P
    hair = P(3, [(0, 0), (0, 300), (-100, -500)], 300)
    g = shape_to_shapely(hair)
    assert abs(g.bounds[3] - 450) < 1         # was ~1050: a 0.75 mm spike above the turn
    sq = shape_to_shapely(P(3, [(0, 0), (1000, 0), (1000, 1000)], 300))
    assert abs(sq.bounds[1] + 150) < 1 and abs(sq.bounds[2] - 1150) < 1
    assert not sq.contains(__import__('shapely.geometry', fromlist=['Point']).Point(1140, -140))  # round outside corner


def test_a_short_points_at_the_small_clip_not_somewhere_along_the_track():
    """Net A's track runs a long way and just clips net B's pad at its end:
    the short is reported at the clip first (smallest contact that alone
    joins the nets), not where the two nets' growth happens to meet."""
    s = _board()
    s.rect(3, 300, 4700, 900, 5300, pin="A1")
    s.rect(3, 6140, 4700, 6700, 5300, pin="B1")
    s.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    s.path(3, [(600, 5000), (600, 8000), (6000, 8000), (6000, 5000)], 300, cap="round")
    sh = s.find_shorts(cell_name="TOP")
    assert len(sh) == 1
    x, y = sh[0]["at"][0]
    assert 6100 <= x <= 6200 and 4800 <= y <= 5200


def test_an_edit_that_makes_a_short_is_undone_and_reported():
    """Shorts are never allowed: the edit that joins two nets is undone
    straight after, and the status bar says so."""
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    s0 = _board()
    s0.rect(3, 300, 4700, 900, 5300, pin="A1")
    s0.rect(3, 300, 6700, 900, 7300, pin="B1")
    s0.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    s0.path(3, [(600, 5000), (4000, 5000)], 300)
    s0.path(3, [(600, 7000), (4000, 7000)], 300)
    try:
        app = App(s0.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        s = app.session
        s.current_cell_name = "TOP"
        app.canvas.cell_name = "TOP"
        app.refresh_all()                                  # baseline: no shorts
        n = len(s.cell.shapes)
        s.checkpoint()
        s.path(3, [(3000, 5000), (3000, 7000)], 300)       # joins A and B
        app.refresh_all()
        app.update()                                       # the deferred block runs
        msg = app.status.get()
        assert msg.startswith("SHORT BLOCKED") and "A + B" in msg
        assert s.find_shorts(cell_name="TOP") == []
        assert len(s.cell.shapes) == n
    finally:
        app.destroy()


def test_a_short_already_in_the_design_is_highlighted_not_undone():
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    s0 = _board()
    s0.rect(3, 300, 4700, 900, 5300, pin="A1")
    s0.rect(3, 300, 6700, 900, 7300, pin="B1")
    s0.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    s0.path(3, [(600, 5000), (4000, 5000)], 300)
    s0.path(3, [(600, 7000), (4000, 7000)], 300)
    s0.path(3, [(3000, 5000), (3000, 7000)], 300)          # the short, there from the start
    try:
        app = App(s0.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        s = app.session
        s.current_cell_name = "TOP"
        app.canvas.cell_name = "TOP"
        app.refresh_all()
        app.update()
        assert len(s.find_shorts(cell_name="TOP")) == 1    # still there
        ov = app.canvas.short_highlight
        assert ov and ov[0]["nets"] == ["A", "B"] and ov[0]["pieces"] and ov[0]["at"]
        assert app.canvas.find_withtag("short_highlight")
        app.highlight_shorts_var.set(False)
        app._toggle_highlight_shorts()
        assert not app.canvas.find_withtag("short_highlight")
        app._goto_next_short()                             # turns it back on
        assert app.highlight_shorts and app.canvas.find_withtag("short_highlight")
        assert "short 1 of 1" in app.status.get() and "A + B" in app.status.get()
    finally:
        app.destroy()


def test_shorts_overlay_gives_the_shorted_copper_and_where_it_meets():
    s = _board()
    s.rect(3, 300, 4700, 900, 5300, pin="A1")
    s.rect(3, 5700, 8700, 6300, 9300, pin="B1")
    s.set_net_names({"IO.A1": "A", "IO.B1": "B"})
    assert s.shorts_overlay(cell_name="TOP") == []
    s.path(3, [(600, 5000), (8000, 5000)], 300)
    s.path(3, [(6000, 9000), (6000, 5000)], 300)
    ov = s.shorts_overlay(cell_name="TOP")
    assert len(ov) == 1 and ov[0]["nets"] == ["A", "B"]
    from shapely.ops import unary_union
    b = unary_union([g for _l, g in ov[0]["pieces"]]).bounds
    assert b[0] <= 600 and b[2] >= 8000 and b[3] >= 9000
    assert ov[0]["at"]


def test_shorts_window_and_command_go_to_each_spot():
    """Edit > Shorts... lists every spot where a short's nets meet and
    zooms to the one picked; SHORTS / SHORTS NEXT / SHORTS <n> step
    through the same spots; Go to Next Short too."""
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    from hlayout.gui.commands import CommandInterpreter
    from hlayout.gui.shorts_window import open_shorts_window, short_points
    s0 = _board()
    s0.rect(3, 300, 4700, 900, 5300, pin="A1")
    s0.rect(3, 300, 6700, 900, 7300, pin="B1")
    s0.rect(3, 300, 10700, 900, 11300, pin="C1")
    s0.set_net_names({"IO.A1": "A", "IO.B1": "B", "IO.C1": "C"})
    s0.path(3, [(600, 5000), (9000, 5000)], 300)
    s0.path(3, [(600, 7000), (9000, 7000)], 300)
    s0.path(3, [(600, 11000), (9000, 11000)], 300)
    s0.path(3, [(2000, 5000), (2000, 7000)], 300)          # A + B, near x = 2 mm
    s0.path(3, [(8000, 7000), (8000, 11000)], 300)         # B + C, near x = 8 mm
    try:
        app = App(s0.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        s = app.session
        s.current_cell_name = "TOP"
        app.canvas.cell_name = "TOP"
        app.refresh_all()
        app.update()
        pts = short_points(s.shorts_overlay(cell_name="TOP"))
        assert len(pts) >= 2 and all(p["at"] for p in pts)
        cv = app.canvas
        win = open_shorts_window(app)
        assert len(win.points) == len(pts)
        for i in range(len(pts)):
            p = win.select(i)
            x, y = p["at"]
            px, py = cv.to_px(x, y)
            w, h = cv.winfo_width(), cv.winfo_height()
            assert abs(px - w / 2) < w * 0.1 and abs(py - h / 2) < h * 0.1   # centred on it
            assert cv.short_cursor == i
        assert win.step(1)["point"] >= 1                     # wraps round
        win.close()
        ci = CommandInterpreter(s, None, view=cv)
        out = ci.run("SHORTS")
        assert out.splitlines()[0].startswith("1 short(s)") or "short(s)" in out.splitlines()[0]
        assert "spot 1 of" in out and cv.short_cursor == 0
        assert ci.run("SHORTS NEXT").startswith("spot 2 of")
        assert ci.run(f"SHORTS {len(pts)}").startswith(f"spot {len(pts)} of")
        assert ci.run("SHORTS NEXT").startswith("spot 1 of")            # wraps
        assert ci.run("SHORTS PREV").startswith(f"spot {len(pts)} of")
        assert "spot" not in ci.run("SHORTS LIST")
        assert ci.run("SHORTS 99").startswith("error")
        cv.short_cursor = -1
        app._goto_next_short()
        assert app.status.get().startswith("spot 1 of") and cv.short_cursor == 0
    finally:
        app.destroy()


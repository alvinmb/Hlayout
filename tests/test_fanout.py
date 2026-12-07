# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fan Out Die Bonds (Session.fan_out_die_bonds / FANOUT)."""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.errors import LayoutError
from hlayout.core.shapes import Path, Rectangle
from hlayout.io.techfile import load_bond_rules, load_route_rules, save_bond_rules, save_route_rules
from hlayout.scripting import Session


def _die_board(rotation=0, finger_shape="rect"):
    """An 8-pad dual-in-line die (like OP249: pads 1-4 down the left, 5-8
    up the right) on a 1st-conductor attach pad, placed as U1."""
    s = Session.new("FAN")
    rr = load_route_rules(s.library); rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    br = load_bond_rules(s.library)
    br.update(layer=59, width=30, pad=100, min_length=300, max_length=5000, die_pad_layers=[58],
              finger_shape=finger_shape)
    save_bond_rules(s.library, br)
    s.new_cell("PAD")
    s.rect(58, -50, -50, 50, 50)
    s.new_cell("DIE")
    s.rect(3, -1300, -1800, 1300, 1800)                         # die attach pad
    for i, (x, y) in enumerate([(-765, 1000), (-765, 333), (-765, -333), (-765, -1000),
                                (765, -1000), (765, -333), (765, 333), (765, 1000)], 1):
        s.sref("PAD", (x, y)).pin = str(i)
    s.new_cell("TOP")
    s.rect(57, -20000, -20000, 20000, 20000)
    s.sref("DIE", (0, 0), rotation=rotation).label = "U1"
    s.set_net_names({f"U1.{p}": f"N{p}" for p in (1, 2, 3, 5, 6, 7, 8)}
                    | {"U1.4": "unconnected-(U1-Pad4)"})
    return s


def _bonds(s):
    return [sh for sh in s.cell.shapes if isinstance(sh, Path) and sh.layer == 59]


def _fingers(s):
    return [sh for sh in s.cell.shapes if isinstance(sh, Rectangle) and sh.layer == 3]


def _cross(a, b, c, d):
    o = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return o(a, b, c) * o(a, b, d) < 0 and o(c, d, a) * o(c, d, b) < 0


@pytest.mark.parametrize("rot", [0, 90])
def test_every_pad_with_a_net_gets_a_finger_and_a_bond(rot):
    s = _die_board(rot)
    r = s.fan_out_die_bonds()
    assert r["dies"]["U1"] == ["1", "2", "3", "5", "6", "7", "8"] and not r["skipped"]
    bonds, fingers = _bonds(s), _fingers(s)
    assert len(bonds) == 7 and len(fingers) == 7
    segs = [(tuple(b.points[0]), tuple(b.points[-1])) for b in bonds]
    assert not any(_cross(*a, *b) for i, a in enumerate(segs) for b in segs[i + 1:])
    for a, b in segs:
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        assert 300 <= L <= 5000
    die = (-1300, -1800, 1300, 1800) if rot == 0 else (-1800, -1300, 1800, 1300)
    for f in fingers:                                   # clear of the die attach pad
        x0, y0, x1, y1 = f.bbox()
        assert x1 <= die[0] - 249 or x0 >= die[2] + 249 or y1 <= die[1] - 249 or y0 >= die[3] + 249
    for i, f in enumerate(fingers):                     # 150 um apart at least
        for g in fingers[i + 1:]:
            a, b = f.bbox(), g.bbox()
            gx = max(a[0] - b[2], b[0] - a[2])
            gy = max(a[1] - b[3], b[1] - a[3])
            assert max(gx, gy) >= 149
    # the landings are named as the die pads
    names = {tuple(p[2]) for p in s.bond_landings()}
    assert ("U1.1",) in names and ("U1.8",) in names


def test_rerun_replaces_and_all_pads_bonds_every_pad():
    s = _die_board()
    s.fan_out_die_bonds()
    s.fan_out_die_bonds(all_pads=True, gap=400)
    assert len(_bonds(s)) == 8 and len(_fingers(s)) == 8
    s.undo()
    assert len(_bonds(s)) == 7


def test_fanout_needs_the_die_pad_layers():
    s = _die_board()
    br = load_bond_rules(s.library); br["die_pad_layers"] = []
    save_bond_rules(s.library, br)
    with pytest.raises(LayoutError, match="die pad layers"):
        s.fan_out_die_bonds()


def test_a_backside_contact_is_not_a_bond_pad():
    from hlayout.scripting.fanout import die_pads
    s = _die_board()
    s.new_cell("ZPAD")
    s.rect(58, -100, -100, 100, 100)
    s.new_cell("ZENER")
    s.rect(3, -500, -500, 500, 500, pin="1")          # cathode: the die attach pad
    s.sref("ZPAD", (0, 0)).pin = "2"                    # anode: the bond pad
    assert die_pads(s.library, "ZENER", [58]) == {"2": (0.0, 0.0)}


@pytest.mark.parametrize("top_pads, bonds", [(["2"], 1), (["1", "2"], 2)])
def test_diode_one_bond_transistor_two(top_pads, bonds):
    """A diode / zener: cathode on the backside (the attach pad), one bond
    to the anode. A transistor: collector on the backside, two bonds (base
    and emitter)."""
    s = _die_board()
    s.new_cell("BPAD")
    s.rect(58, -60, -60, 60, 60)
    s.new_cell("SMALLDIE")
    back = "3" if len(top_pads) == 2 else "1"
    s.rect(3, -500, -500, 500, 500, pin=back)            # backside contact
    for k, p in enumerate(top_pads):
        s.sref("BPAD", (-200 + 400 * k if len(top_pads) == 2 else 0, 0)).pin = p
    s.use_cell("TOP")
    s.sref("SMALLDIE", (8000, 0)).label = "Q1"
    s.set_net_names({f"Q1.{p}": f"Q{p}" for p in top_pads + [back]}, replace=False)
    r = s.fan_out_die_bonds(refs=["Q1"])
    assert r["dies"]["Q1"] == sorted(top_pads) and r["fingers"] == bonds


def test_a_backside_contact_stays_reachable_through_the_die_keepout():
    from shapely.geometry import Point, Polygon
    s = _die_board()
    s.new_cell("ZPAD")
    s.rect(58, -100, -100, 100, 100)
    s.new_cell("ZENER")
    s.rect(20, -250, -250, 250, 250)
    s.rect(3, -500, -500, 500, 500, pin="1")
    s.sref("ZPAD", (0, 0)).pin = "2"
    s.use_cell("TOP")
    s.sref("ZENER", (9000, 0)).label = "D1"
    ko = s._route_keepouts(s.cell, (3, 5), s.freerouting_rules())
    polys = [Polygon(p) for l, p in ko if l == 3]
    assert not any(p.contains(Point(9000 + 500, 0)) for p in polys)    # the cathode pad edge


def test_the_router_sees_the_fanned_out_fingers_as_drawn(tmp_path):
    s = _die_board()
    s.fan_out_die_bonds()
    p = tmp_path / "f.dsn"
    s.export_dsn(str(p))
    txt = p.read_text()
    assert "PAD_L3_250x400" in txt or "PAD_L3_400x250" in txt     # the fingers, not 400 squares
    assert "PAD_L3_400x400" not in txt


def test_move_bond_finger_moves_a_fanned_out_finger_and_its_bond():
    s = _die_board()
    s.fan_out_die_bonds()
    f = sorted(_fingers(s), key=lambda r: r.bbox()[0])[0]
    x0, y0, x1, y1 = f.bbox()
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    r = s.move_bond_finger((cx, cy), (cx - 300, cy))
    assert r["wires"] and abs(f.bbox()[0] - (x0 - 300)) < 1
    ends = [tuple(b.points[-1]) for b in _bonds(s)] + [tuple(b.points[0]) for b in _bonds(s)]
    assert (round(cx - 300), round(cy)) in ends
    # the bond's end disc went with it
    discs = [sh for sh in s.cell.shapes if sh.layer == 59 and not isinstance(sh, Path)]
    assert any(abs((d.bbox()[0] + d.bbox()[2]) / 2 - (cx - 300)) <= 2 for d in discs)
    s.undo()
    assert abs(f.bbox()[0] - x0) < 1 or abs(sorted(_fingers(s), key=lambda r: r.bbox()[0])[0].bbox()[0] - x0) < 1


def test_a_finger_whose_bond_was_moved_off_it_still_moves_and_rebonds():
    s = _die_board()
    s.fan_out_die_bonds()
    f = sorted(_fingers(s), key=lambda r: r.bbox()[0])[0]
    x0, y0, x1, y1 = f.bbox()
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    # the bond end now just off the finger (pulled by hand -- Move Wire
    # Bond takes the finger along, so set the end directly)
    b = next(b for b in _bonds(s) if any(abs(p[0] - cx) <= 2 and abs(p[1] - cy) <= 2
                                         for p in b.points))
    b.points = [(round(x0 - 150), round(cy)) if abs(p[0] - cx) <= 2 and abs(p[1] - cy) <= 2
                else tuple(p) for p in b.points]
    r = s.move_bond_finger((cx, cy), (cx - 400, cy))
    assert r["rebonded"] and r["wires"]
    ends = [tuple(b.points[k]) for b in _bonds(s) for k in (0, -1)]
    assert (round(cx - 400), round(cy)) in ends                  # back on the finger's new centre


def test_moving_a_bonded_die_takes_its_bonds_and_fingers_with_it():
    """Auto Place's apply(): a die that has been fanned out keeps its wire
    bonds and bond fingers -- they move and turn with it (fitting them to
    their nets afterwards is test_bondfit's)."""
    from types import SimpleNamespace
    from hlayout.scripting.autoplace_session import apply
    s = _die_board(0)
    s.fan_out_die_bonds(fit=False)
    rel = lambda pt, o, rot: (lambda x, y: (round(x), round(y)))(
        *({0: (pt[0] - o[0], pt[1] - o[1]),
           90: (pt[1] - o[1], -(pt[0] - o[0]))}[rot]))
    before = sorted(tuple(rel(p, (0, 0), 0) for p in b.points) for b in _bonds(s))
    fb = sorted(tuple(sorted(rel(p, (0, 0), 0) for p in f.points)) for f in _fingers(s))
    ballc = len([sh for sh in s.cell.shapes if sh.layer == 59])
    placer = SimpleNamespace(parts=[SimpleNamespace(ref="U1", cell="DIE", x=5000, y=-3000, rot=90)])
    info = {"cell": "TOP", "netlist": SimpleNamespace(pad_nets=lambda: {}),
            "settings": {"fit_bonds": False}}
    with s._batch():
        apply(s, placer, info)
    assert info["carried"] == {"bonds": 7, "fingers": 7}
    after = sorted(tuple(rel(p, (5000, -3000), 90) for p in b.points) for b in _bonds(s))
    assert after == before
    fa = sorted(tuple(sorted(rel(p, (5000, -3000), 90) for p in f.points)) for f in _fingers(s))
    assert fa == fb
    assert len([sh for sh in s.cell.shapes if sh.layer == 59]) == ballc
    # every bond still starts on one of the die's pads where the die now is
    from hlayout.scripting.fanout import die_pads
    from hlayout.scripting.autoplace_session import _xf
    r = next(r for r in s.cell.srefs if r.label == "U1")
    pads = [_xf(r)(v) for v in die_pads(s.library, "DIE", [58]).values()]
    for b in _bonds(s):
        assert any(abs(b.points[0][0] - x) <= 1 and abs(b.points[0][1] - y) <= 1 for x, y in pads) or \
            any(abs(b.points[1][0] - x) <= 1 and abs(b.points[1][1] - y) <= 1 for x, y in pads)


def test_die_fanout_is_what_a_drag_moves_with_the_die():
    """die_fanout(): the bonds, end balls and fingers of a fanned-out die --
    what the canvas drags along live with it -- and nothing else."""
    from hlayout.scripting.fanout import die_fanout
    s = _die_board(0)
    s.fan_out_die_bonds()
    s.rect(3, 15000, 15000, 15400, 15400)             # an unrelated pad: not taken
    got = die_fanout(s, "TOP", ["U1"])
    bonds = [g for g in got if isinstance(g, Path)]
    fingers = [g for g in got if isinstance(g, Rectangle)]
    balls = [g for g in got if not isinstance(g, (Path, Rectangle))]
    assert len(bonds) == 7 and len(fingers) == 7
    assert len(balls) == len([sh for sh in s.cell.shapes if sh.layer == 59
                              and not isinstance(sh, Path)])
    assert all(f.bbox()[0] < 15000 for f in fingers)
    assert die_fanout(s, "TOP", ["NOPE"]) == []


def test_dragging_a_die_on_the_canvas_takes_its_fan_out_along_live():
    """The canvas drag: the die's bonds and fingers follow it while it is
    dragged, land on its pads after the release, and carry_bonds() doesn't
    move them a second time."""
    tk = pytest.importorskip("tkinter")
    import types
    from hlayout.gui.canvas import LayoutCanvas
    from hlayout.scripting.fanout import die_fanout, die_pads
    from hlayout.scripting.autoplace_session import _xf
    s = _die_board(0)
    s.fan_out_die_bonds()
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    try:
        cv = LayoutCanvas(root, s.library)
        cv.set_cell("TOP")
        cv.checkpoint = s.checkpoint
        cv.die_attachments = lambda refs: die_fanout(s, "TOP", [r.label for r in refs])
        r = next(x for x in s.cell.srefs if x.label == "U1")
        att = die_fanout(s, "TOP", ["U1"])
        before = [list(a.points) for a in att]
        pos = {"v": (0, 0)}
        cv.to_dbu = lambda x, y: pos["v"]
        cv.draw_mode, cv.snap_enabled = "select", False
        cv.selected, cv.selected_multi, cv._group_drag = ("sref", r), [], False
        cv._marquee_start_mouse, cv._drag_checkpointed = None, False
        cv._drag_start_mouse, cv._drag_snapshot = (0, 0), ("origin", r.origin)
        cv._die_attached = cv._fanout_of([r])
        ev = types.SimpleNamespace(x=0, y=0)
        pos["v"] = (600, 0)
        cv._on_drag_motion(ev)
        assert {(a.points[0][0] - b[0][0]) for a, b in zip(att, before)} == {600}
        pos["v"] = (2000, -1000)
        cv._on_drag_motion(ev)
        cv._on_release(ev)
        assert r.origin == (2000, -1000)
        assert {(a.points[0][0] - b[0][0], a.points[0][1] - b[0][1])
                for a, b in zip(att, before)} == {(2000, -1000)}
        pads = [_xf(r)(v) for v in die_pads(s.library, "DIE", [58]).values()]
        for b in (a for a in att if isinstance(a, Path)):
            assert any(abs(b.points[k][0] - x) <= 1 and abs(b.points[k][1] - y) <= 1
                       for k in (0, 1) for x, y in pads)
    finally:
        root.destroy()




def test_round_fingers_are_drawn_carried_refitted_and_replaced():
    """Bond rules finger_shape "round" (the default): a 150 um round land
    under each bond end; moving the die carries the lands; Fit Bonds and
    Move Bond Finger move them; re-fanning as rectangles leaves no round
    land behind."""
    from types import SimpleNamespace
    from hlayout.core.shapes import Polygon
    from hlayout.scripting.autoplace_session import apply
    from hlayout.scripting.fanout import bond_faults
    s = _die_board(0, finger_shape="round")
    assert load_bond_rules(s.library)["finger_d"] == 150
    r = s.fan_out_die_bonds(fit=False)
    assert r["shape"] == "round" and r["fingers"] == 7
    lands = [sh for sh in s.cell.shapes if isinstance(sh, Polygon) and sh.layer == 3]
    assert len(lands) == 7 and not _fingers(s)
    for f in lands:
        x0, y0, x1, y1 = f.bbox()
        assert abs((x1 - x0) - 150) <= 2 and abs((y1 - y0) - 150) <= 2
    assert bond_faults(s, "TOP") == []
    placer = SimpleNamespace(parts=[SimpleNamespace(ref="U1", cell="DIE", x=5000, y=-3000, rot=90)])
    info = {"cell": "TOP", "netlist": SimpleNamespace(pad_nets=lambda: {}),
            "settings": {"fit_bonds": False}}
    with s._batch():
        apply(s, placer, info)
    assert info["carried"] == {"bonds": 7, "fingers": 7}
    assert bond_faults(s, "TOP") == []
    s.fit_bonds()
    assert bond_faults(s, "TOP") == []
    f = lands[0]
    x0, y0, x1, y1 = f.bbox()
    c = ((x0 + x1) / 2, (y0 + y1) / 2)
    s.move_bond_finger(c, (c[0] + 50, c[1]))
    assert bond_faults(s, "TOP") == []
    # (apply() above merged the stub netlist's empty pad nets in)
    s.set_net_names({f"U1.{p}": f"N{p}" for p in (1, 2, 3, 5, 6, 7, 8)})
    s.fan_out_die_bonds(fit=False, finger_shape="rect")
    assert not [sh for sh in s.cell.shapes if isinstance(sh, Polygon) and sh.layer == 3]
    assert len(_fingers(s)) == 7


def test_track_channel_under_bonds_keeps_fingers_three_track_widths_off():
    """Wire Bonds tab "track channel under bonds": every finger at least three
    track widths (or a track and two clearances) from the die's attach pad,
    so a track can pass between them under the bond. Off by default."""
    from hlayout.scripting.fanout import finger_gap
    R = {"signal_width": 300, "clearance": 300, "die_keepout": 300}
    assert finger_gap(R) == 650 and finger_gap(R, True) == 900
    assert finger_gap(dict(R, clearance=400), True) == 1100
    s = _die_board(0)
    assert load_bond_rules(s.library)["bond_channel"] is False
    br = load_bond_rules(s.library)
    br["bond_channel"] = True
    save_bond_rules(s.library, br)
    s.set_freerouting_rules(signal_width=300, clearance=300, die_keepout=300)
    s.fan_out_die_bonds(fit=False)
    pad = (-1300, -1800, 1300, 1800)                    # the die's attach pad
    for f in _fingers(s):
        x0, y0, x1, y1 = f.bbox()
        dx = max(pad[0] - x1, x0 - pad[2], 0)
        dy = max(pad[1] - y1, y0 - pad[3], 0)
        assert max(dx, dy) >= 900 - 1

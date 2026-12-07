# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Arrow-key nudges of wire-bond items (LayoutCanvas.nudge_selected): a
bond finger takes its wires, a disc moves its bond end, a wire takes its
discs, and Move Wire Bond / Move Bond Finger step the picked item. The
canvas methods run on a stand-in object, so no Tk is needed."""
import importlib.util
import os
import shutil
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest.importorskip("shapely")

from hlayout.core.shapes import Path, Rectangle  # noqa: E402
from hlayout.io.techfile import load_bond_rules  # noqa: E402
from hlayout.scripting import Session  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
OPAMP = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_op_amp_C&W", "op_amp_C&W.gds")
GUI = os.path.join(ROOT, "hlayout", "gui")


def _canvas_class():
    """LayoutCanvas, loaded with Tk stubbed out when there is no Tk (the
    stubs are taken away again afterwards)."""
    try:
        import tkinter  # noqa: F401
        from hlayout.gui.canvas import LayoutCanvas
        return LayoutCanvas
    except ImportError:
        pass

    class Any:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, n):
            return Any()

        def __call__(self, *a, **k):
            return Any()

    def mod(n):
        m = types.ModuleType(n)
        m.__getattr__ = lambda a: Any
        return m
    names = ("tkinter", "tkinter.ttk", "tkinter.font", "tkinter.simpledialog",
             "hlayout.gui", "hlayout.gui.canvas")
    saved = {k: sys.modules.get(k) for k in names}
    try:
        tk = mod("tkinter")
        tk.Canvas = type("Canvas", (), {})
        tk.ROUND, tk.PROJECTING, tk.BUTT = "round", "projecting", "butt"
        for sub in ("ttk", "font", "simpledialog"):
            sys.modules["tkinter." + sub] = m = mod("tkinter." + sub)
            setattr(tk, sub, m)
        sys.modules["tkinter"] = tk
        if saved["hlayout.gui"] is None:
            g = types.ModuleType("hlayout.gui")
            g.__path__ = [GUI]
            sys.modules["hlayout.gui"] = g
        spec = importlib.util.spec_from_file_location("hlayout.gui.canvas",
                                                      os.path.join(GUI, "canvas.py"))
        cv = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cv
        spec.loader.exec_module(cv)
        return cv.LayoutCanvas
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


@pytest.fixture
def rig(tmp_path):
    if not os.path.isfile(OPAMP):
        pytest.skip("op_amp example not present")
    dst = tmp_path / "op_amp.gds"
    shutil.copy(OPAMP, dst)
    if os.path.isfile(OPAMP + ".hlaux"):
        shutil.copy(OPAMP + ".hlaux", str(dst) + ".hlaux")
    s = Session.open_design(str(dst))
    lc = _canvas_class()
    name = s.current_cell_name
    cell = s.library.get_cell(name)

    class Hooks:
        session = s

        def finger_at(self, pt):
            return s._hybrid_pad_at(cell, pt, 50)[0]

        def _tol(self):
            return 50

    class F:
        pass
    for n in ("nudge_selected", "_nudge_tool_grab", "_nudge_bond_item", "_bond_session",
              "_bond_layer_no", "_nudge_failed", "_find_bond_to_move", "_fanout_of",
              "_is_bond", "_bond_pick", "_bond_attachments", "_bond_land_end",
              "_group_carry", "_wire_bond_layers"):
        setattr(F, n, lc.__dict__[n])
    f = F()
    f.library, f.cell_name, f.selected_multi, f.selected = s.library, name, [], None
    f.hybrid_hooks, f.msgs, f._pending_points = Hooks(), [], []
    f.on_mode_status = f.msgs.append
    f.checkpoint = f._after_edit = f.redraw = lambda: None
    f.grid_dbu, f.ortho_enabled, f.draw_mode = 50, True, "select"

    def die_attachments(refs):                  # as App._die_attachments
        from hlayout.scripting.fanout import die_fanout
        locked = s.locked_parts(name)
        labels = [r.label for r in refs if r.label and r.label not in locked]
        return die_fanout(s, name, labels) if labels else []
    f.die_attachments = die_attachments
    blay = int(load_bond_rules(s.library)["layer"])
    bonds = [sh for sh in cell.shapes if isinstance(sh, Path) and sh.layer == blay
             and len(sh.points) == 2]
    if not bonds:
        pytest.skip("no wire bonds on this board")
    return types.SimpleNamespace(s=s, cell=cell, f=f, blay=blay, bonds=bonds)


def _ends_on(r, sh):
    x0, y0, x1, y1 = sh.bbox()
    return sorted(tuple(p) for b in r.bonds for p in b.points
                  if x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1)


def _finger(r):
    for sh in r.cell.shapes:
        if isinstance(sh, Rectangle) and sh.layer != r.blay and _ends_on(r, sh):
            x0, y0, x1, y1 = sh.bbox()
            if r.s._hybrid_pad_at(r.cell, ((x0 + x1) / 2, (y0 + y1) / 2), 0)[0] is sh:
                return sh
    pytest.skip("no bond finger here")


def test_arrows_move_a_bond_finger_with_its_wires(rig):
    fing = _finger(rig)
    b0, e0 = fing.bbox(), _ends_on(rig, fing)
    rig.f.selected = ("shape", fing)
    assert rig.f.nudge_selected(50, 0) is True
    assert fing.bbox()[0] == b0[0] + 50
    assert _ends_on(rig, fing) == [(x + 50, y) for x, y in e0]


def test_arrows_on_a_die_bond_wire_move_its_substrate_end_not_its_die_end(rig):
    """Moving the whole wire pulled its die end off the pad (the bond then
    connected nothing). The arrows move the bond's substrate end -- with
    its finger -- and the die end stays on its pad."""
    for w in rig.bonds:
        land = rig.f._bond_land_end(w)
        if land is not None:
            break
    else:
        pytest.skip("no die bond here")
    die_end = next(tuple(p) for p in w.points if tuple(p) != land)
    for step in ((-50, 0), (50, 0), (0, 50), (0, -50)):
        if rig.f.nudge_selected(*step) if rig.f.__setattr__("selected", ("shape", w)) is None \
                else False:
            pts = [tuple(p) for p in w.points]
            assert die_end in pts
            assert (land[0] + step[0], land[1] + step[1]) in pts
            return
    pytest.skip("no step was within the bond rules")


def test_arrows_on_a_disc_move_that_bond_end_within_the_rules(rig):
    discs = [sh for sh in rig.cell.shapes if sh.layer == rig.blay and sh not in rig.bonds]
    for d in discs:
        d0 = d.bbox()
        rig.f.selected = ("shape", d)
        for step in ((50, 0), (-50, 0), (0, 50), (0, -50)):
            if rig.f.nudge_selected(*step):
                assert d.bbox()[0] == d0[0] + step[0] and d.bbox()[1] == d0[1] + step[1]
                return
            assert d.bbox() == d0                 # a refused step changes nothing
            assert rig.f.msgs[-1].startswith("Move:")
    pytest.skip("no disc could move")


def test_the_move_tools_step_the_picked_item(rig):
    f = rig.f
    shorts0 = len(rig.s.find_shorts())
    f.draw_mode = "move_bond"
    assert f.nudge_selected(50, 0) is False and "click the bond end first" in f.msgs[-1]
    for b in rig.bonds:
        p0 = tuple(b.points[0])
        f._pending_points = [p0]
        if f.nudge_selected(50, 0):
            assert f._pending_points == [(p0[0] + 50, p0[1])]
            assert (p0[0] + 50, p0[1]) in [tuple(p) for p in b.points]
            break
    else:
        pytest.skip("no bond end could step")
    fing = _finger(rig)
    x0, y0, x1, y1 = fing.bbox()
    f.draw_mode = "move_finger"
    f._pending_points = [((x0 + x1) / 2, (y0 + y1) / 2)]
    assert f.nudge_selected(0, -50) is True
    assert fing.bbox()[1] == y0 - 50
    assert f.nudge_selected(0, -50) is True           # the pick followed: keep stepping
    assert fing.bbox()[1] == y0 - 100
    assert len(rig.s.find_shorts()) <= shorts0


def test_ordinary_copper_still_moves_the_old_way(rig):
    plain = next(sh for sh in rig.cell.shapes if isinstance(sh, Rectangle)
                 and sh.layer != rig.blay and not _ends_on(rig, sh))
    rig.f.selected = ("shape", plain)
    assert rig.f._nudge_bond_item(plain, 50, 0) is None


def test_arrows_move_a_die_with_its_bonds_like_a_drag(rig):
    from hlayout.scripting.fanout import die_fanout
    locked = rig.s.locked_parts(rig.s.current_cell_name)
    for ref in rig.cell.srefs:
        if not ref.label or ref.label in locked:
            continue
        att = die_fanout(rig.s, rig.s.current_cell_name, [ref.label])
        if att:
            break
    else:
        pytest.skip("no bare die with bonds here")
    o0, a0 = tuple(ref.origin), [a.bbox() for a in att]
    rig.f.selected = ("sref", ref)
    assert rig.f.nudge_selected(0, 50) is True
    assert tuple(ref.origin) == (o0[0], o0[1] + 50)
    assert [a.bbox()[1] for a in att] == [b[1] + 50 for b in a0]
    rig.f.selected, rig.f.selected_multi = None, [("sref", ref)]
    assert rig.f.nudge_selected(0, -50) is True          # as part of a group too
    assert [a.bbox() for a in att] == a0


def _drag(f, shape, dx, dy):
    """What a mouse drag of a picked shape does (LayoutCanvas._on_drag_motion)."""
    g = type(f).__dict__["_bond_pick"].__globals__
    snap = g["_geom_snapshot"]("shape", shape)
    att = f._bond_attachments(shape)
    g["_apply_translate"](shape, snap, dx, dy)
    g["_apply_attachments"](att, dx, dy)


def test_clicking_a_bond_end_picks_its_finger_or_its_die(rig):
    fing = _finger(rig)
    x0, y0, x1, y1 = fing.bbox()
    end = next(p for b in rig.bonds for p in b.points
               if x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1)
    discs = [d for d in rig.cell.shapes if d.layer == rig.blay and d not in rig.bonds]
    at = lambda p: next(d for d in discs if abs((d.bbox()[0] + d.bbox()[2]) / 2 - p[0]) <= 2
                        and abs((d.bbox()[1] + d.bbox()[3]) / 2 - p[1]) <= 2)
    assert rig.f._bond_pick("shape", at(end)) == ("shape", fing)
    w = next(b for b in rig.bonds if tuple(end) in [tuple(p) for p in b.points])
    die_end = next(p for p in w.points if tuple(p) != tuple(end))
    kind, obj = rig.f._bond_pick("shape", at(die_end))
    assert kind == "sref" and obj.label
    assert rig.f._is_bond(w) and not rig.f._is_bond(fing)


def test_dragging_a_finger_takes_its_bond_ends_and_discs(rig):
    fing = _finger(rig)
    e0, o0 = _ends_on(rig, fing), len(FO_orphans(rig))
    _drag(rig.f, fing, 120, -80)
    assert _ends_on(rig, fing) == sorted((x + 120, y - 80) for x, y in e0)
    assert len(FO_orphans(rig)) == o0                  # no new orphan


def FO_orphans(rig):
    from hlayout.scripting import fanout as FO
    return [x for x in FO.orphan_fingers(rig.s, rig.s.current_cell_name)]


def test_dragging_the_substrate_outline_leaves_the_bonds_alone(rig):
    """A big unpinned rectangle -- the substrate outline, a keep-out -- is not
    a bond finger: dragging it must not pull the end of every bond whose end
    lies inside its box (nor the die-end discs)."""
    big = rig.cell.add_rectangle(57, -50000, -50000, 50000, 50000)
    assert rig.f._bond_attachments(big) == []
    before = [list(b.points) for b in rig.bonds]
    discs = [d.bbox() for d in rig.cell.shapes if d.layer == rig.blay and d not in rig.bonds]
    _drag(rig.f, big, -800, 700)
    assert [list(b.points) for b in rig.bonds] == before
    assert [d.bbox() for d in rig.cell.shapes if d.layer == rig.blay and d not in rig.bonds] == discs

# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Schematic interactive placement: the KiCad schematic reader, part
states, placing near connections, the SCHPLACE command and the window."""
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
EX = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_op_amp_C&W")
SCH = os.path.join(EX, "op_amp.kicad_sch")
NET = os.path.join(EX, "op_amp.net")
GDS = os.path.join(EX, "op_amp_C&W.gds")

needs_example = pytest.mark.skipif(not (os.path.isfile(SCH) and os.path.isfile(NET)
                                        and os.path.isfile(GDS)),
                                   reason="op_amp example not present")


# --- reader ---------------------------------------------------------------------------

def test_parse_sexpr_atoms_strings_and_nesting():
    from hlayout.io.kicad_sch import Sym, parse_sexpr
    e = parse_sexpr('(a (b 1 "two words") "q\\"x" c)')
    assert e[0] == "a" and isinstance(e[0], Sym)
    assert e[1] == ["b", "1", "two words"]
    assert e[2] == 'q"x' and not isinstance(e[2], Sym)


def test_symbol_transform_mirror_then_rotate_then_flip():
    from hlayout.io.kicad_sch import Symbol
    s = Symbol("L:X", "Q1", "", "", 100.0, 50.0)
    assert s.to_sheet(2.0, 3.0) == pytest.approx((102.0, 47.0))       # y up -> y down
    s.rot = 90
    assert s.to_sheet(2.0, 0.0) == pytest.approx((100.0, 48.0))       # CCW: +x -> up
    s.rot, s.mirror = 0, "x"
    assert s.to_sheet(2.0, 3.0) == pytest.approx((102.0, 53.0))


def test_arc_points_follow_the_mid_point():
    from hlayout.io.kicad_sch import arc_points
    pts = arc_points((1, 0), (0, 1), (-1, 0), n=8)
    assert pts[0] == pytest.approx((1, 0)) and pts[-1] == pytest.approx((-1, 0))
    assert all(p[1] >= -1e-9 for p in pts)                 # over the top, not under
    pts = arc_points((1, 0), (0, -1), (-1, 0), n=8)
    assert all(p[1] <= 1e-9 for p in pts)


@needs_example
def test_reads_the_op_amp_schematic_and_pins_land_on_wires():
    from hlayout.io import kicad_sch as ks
    sch = ks.load(SCH)
    refs = sorted(s.ref for s in sch.symbols)
    assert len(refs) == 33 and "J1" in refs and "R11" in refs and "Q20" in refs
    assert len(sch.wires) == 129 and len(sch.junctions) == 40
    ends = {(round(w[0], 2), round(w[1], 2)) for w in sch.wires} | \
        {(round(w[2], 2), round(w[3], 2)) for w in sch.wires}
    labels = {(round(lb.x, 2), round(lb.y, 2)) for lb in sch.labels}
    # every transistor and resistor pin the netlist connects ends on a wire
    from hlayout.io.kicad_netlist import read_netlist
    nl = read_netlist(NET)
    connected = {(n.ref, n.pin) for net in nl.nets if not net.name.lower().startswith("unconnected")
                 for n in net.nodes}
    for s in sch.symbols:
        if s.ref == "J1":
            continue
        for num, p in sch.pin_ends(s).items():
            if (s.ref, num) in connected:
                q = (round(p[0], 2), round(p[1], 2))
                assert q in ends or q in labels, (s.ref, num, q)
    assert ks.schematic_for_netlist(NET) == SCH


# --- placing --------------------------------------------------------------------------

def _session(tmp_path):
    from hlayout.scripting.api import Session
    d = tmp_path / "ex"
    d.mkdir()
    for f in os.listdir(EX):
        src = os.path.join(EX, f)
        if os.path.isfile(src) and (f.startswith("op_amp")):
            shutil.copy(src, d / f)
    s = Session.open_design(str(d / "op_amp_C&W.gds"))
    if s.current_cell_name is None:
        s.current_cell_name = "TOP"
    s.set_autoplace_settings(last_netlist=str(d / "op_amp.net"), schematic_path="")
    return s, d


@needs_example
def test_parts_states_and_header_excluded(tmp_path):
    from hlayout.scripting import schematic_place as sp
    s, _d = _session(tmp_path)
    nl, p = sp.load_netlist(s)
    prts = sp.parts(s, nl, p)
    assert prts["J1"].kind == "header"
    assert prts["R1"].kind == "resistor"
    assert prts["Q1"].kind == "cell" and prts["Q1"].cell
    st = sp.states(s, prts)
    assert st["J1"] == sp.HEADER
    placed = sp.placed_instances(s)
    for ref, state in st.items():
        if ref != "J1":
            assert (state in (sp.PLACED, sp.WRONG)) == (ref in placed), ref
    assert s.schematic_states() == st


@needs_example
def test_place_near_puts_the_part_by_its_connections_one_undo_step(tmp_path):
    from hlayout.scripting import schematic_place as sp
    s, _d = _session(tmp_path)
    cell = s.library.cells[s.current_cell_name]
    placed = sp.placed_instances(s)
    ref = next((r for r in ("Q5", "Q6", "Q1") if r in placed), None)
    if ref is None:
        pytest.skip("example has no placed transistors")
    cell.srefs.remove(placed[ref])
    nl, p = sp.load_netlist(s)
    prts = sp.parts(s, nl, p)
    assert sp.states(s, prts)[ref] == sp.UNPLACED
    target = sp.target_point(s, nl, ref)
    assert target is not None
    n0 = len(cell.srefs)
    r = sp.place_near(s, ref, nl, prts)
    cell = s.library.cells[s.current_cell_name]
    assert r is not None and r.label == ref and len(cell.srefs) == n0 + 1
    assert r.origin[0] % 10 == 0 and r.origin[1] % 10 == 0
    b = sp._sref_box(s, r, sp._bond_layers(s.library))
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    assert ((cx - target[0]) ** 2 + (cy - target[1]) ** 2) ** 0.5 < 15000   # near, not anywhere
    # clear of every other labelled part's body
    for o in cell.srefs:
        if o is r or not o.label or o.label == sp.header_ref(nl):
            continue
        ob = sp._sref_box(s, o, sp._bond_layers(s.library))
        if ob is None:
            continue
        assert not (b[0] < ob[2] and b[2] > ob[0] and b[1] < ob[3] and b[3] > ob[1]), o.label
    assert sp.states(s, prts)[ref] == sp.PLACED
    with pytest.raises(Exception):
        sp.place_near(s, ref, nl, prts)                    # never twice
    s.undo()
    assert ref not in sp.placed_instances(s)


@needs_example
def test_place_resistor_reuses_its_cell_and_header_refused(tmp_path):
    from hlayout.core.errors import LayoutError
    from hlayout.scripting import schematic_place as sp
    s, _d = _session(tmp_path)
    cell = s.library.cells[s.current_cell_name]
    placed = sp.placed_instances(s)
    ref = next((r for r in placed if r.startswith("R") and r in s.library.cells), None)
    if ref is None:
        pytest.skip("example has no placed printed resistor cell named by its ref")
    cn = placed[ref].cell_name
    cell.srefs.remove(placed[ref])
    ncells = len(s.library.cells)
    r = s.place_from_schematic(ref, at=(0, 0))
    assert r is not None and r.label == ref and r.cell_name == cn
    assert len(s.library.cells) == ncells                 # no R3_2
    with pytest.raises(LayoutError):
        s.place_from_schematic("J1", at=(0, 0))


@needs_example
def test_next_unplaced_prefers_the_best_connected(tmp_path):
    from hlayout.scripting import schematic_place as sp
    s, _d = _session(tmp_path)
    cell = s.library.cells[s.current_cell_name]
    placed = sp.placed_instances(s)
    gone = [r for r in ("Q1", "Q2", "C1") if r in placed]
    if len(gone) < 2:
        pytest.skip("example not placed")
    for r in gone:
        cell.srefs.remove(placed[r])
    nl, p = sp.load_netlist(s)
    prts = sp.parts(s, nl, p)
    st = sp.states(s, prts)
    best = sp.next_unplaced(s, nl, prts, st)
    assert best in gone
    hdr = sp.header_ref(nl)
    done = {r for r, x in st.items() if x == sp.PLACED}
    score = {r: sum(1 for o, _ in sp._connections(nl, r) if o in done or o == hdr) for r in gone}
    assert score[best] == max(score.values())


# --- window -----------------------------------------------------------------------------

def _app(tmp_path):
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    s, d = _session(tmp_path)
    try:
        app = App(s.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    app.session.current_cell_name = s.current_cell_name
    app.canvas.set_cell(s.current_cell_name)
    app.update()
    return app, d


@needs_example
def test_window_colours_place_and_cross_probe(tmp_path):
    from hlayout.gui.schematic_window import open_schematic_window
    from hlayout.scripting import schematic_place as sp
    app, d = _app(tmp_path)
    try:
        lib = app.session.library
        cell = lib.cells[app.session.current_cell_name]
        placed = sp.placed_instances(app.session)
        ref = next((r for r in ("Q5", "Q6", "Q1") if r in placed), None)
        if ref is None:
            pytest.skip("example not placed")
        cell.srefs.remove(placed[ref])
        win = open_schematic_window(app, tile=False)
        app.update()
        assert win.sch_path and win.sch_path.endswith("op_amp.kicad_sch")
        assert len(win.views) == 1 and len(win.views[0].sheet.symbols) == 33
        assert win.state_of(ref) == sp.UNPLACED and win.state_of("J1") == sp.HEADER
        assert "Placed" in win.count_var.get()
        win.click(ref)
        app.update()
        assert win.state_of(ref) == sp.PLACED
        assert ref in sp.placed_instances(app.session)
        sel = app.canvas.selected
        assert sel and sel[0] == "sref" and sel[1].label == ref
        assert app.canvas.ref_marks.get(ref)                     # marked on the layout
        # layout -> schematic
        other = next(r for r in sp.placed_instances(app.session) if r != ref and r in win.parts)
        app.canvas.focus_ref(other)
        win._poll()
        assert win.selected_ref == other
        # undo -> back to unplaced
        app.session.undo()
        app.refresh_all()
        win.refresh_states()
        assert win.state_of(ref) == sp.UNPLACED
        # a header click places nothing
        n = len(app.session.library.cells[app.session.current_cell_name].srefs)
        win.click("J1")
        assert len(app.session.library.cells[app.session.current_cell_name].srefs) == n
        assert open_schematic_window(app, tile=False) is win
        win.close()
        assert app.canvas.ref_marks == {}
    finally:
        app.destroy()


@needs_example
def test_schplace_command_lists_and_places(tmp_path):
    from hlayout.scripting import schematic_place as sp
    app, d = _app(tmp_path)
    try:
        cell = app.session.library.cells[app.session.current_cell_name]
        placed = sp.placed_instances(app.session)
        ref = next((r for r in ("Q5", "Q6", "Q1") if r in placed), None)
        if ref is None:
            pytest.skip("example not placed")
        cell.srefs.remove(placed[ref])
        from hlayout.gui.commands import CommandInterpreter
        ci = CommandInterpreter(app.session, console=None, view=app.canvas)
        out = ci.run("SCHPLACE LIST")
        assert "unplaced: " in out and ref in out
        out = ci.run(f"SCHPLACE {ref}")
        assert ref in out and ref in sp.placed_instances(app.session)
    finally:
        app.destroy()


def test_menu_has_schematic_placement():
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    from hlayout.core import Library
    try:
        app = App(Library("M"))
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        assert hasattr(app, "schematic_placement")
    finally:
        app.destroy()


@needs_example
def test_place_near_keeps_the_part_off_other_copper(tmp_path):
    """Copper already at the spot aimed for (here a 4 mm square of
    conductor, no net) is never placed on: the part shorts nothing."""
    from shapely.geometry import box
    from hlayout.scripting import schematic_place as sp
    s, _d = _session(tmp_path)
    cell = s.library.cells[s.current_cell_name]
    placed = sp.placed_instances(s)
    ref = next((r for r in ("Q5", "Q6", "Q1") if r in placed), None)
    if ref is None:
        pytest.skip("example not placed")
    cell.srefs.remove(placed[ref])
    nl, p = sp.load_netlist(s)
    prts = sp.parts(s, nl, p)
    tx, ty = sp.target_point(s, nl, ref)
    layer = sorted(sp._copper_layers(s.library))[0]
    cell.add_rectangle(layer, int(tx) - 2000, int(ty) - 2000, int(tx) + 2000, int(ty) + 2000)
    r = sp.place_near(s, ref, nl, prts)
    lay = sp._copper_layers(s.library)
    from shapely.affinity import affine_transform
    g = sp._cell_copper(s.library, r.cell_name, lay, {})
    g = affine_transform(g, sp._matrix(r))
    assert not g.intersects(box(tx - 2000, ty - 2000, tx + 2000, ty + 2000).buffer(100))

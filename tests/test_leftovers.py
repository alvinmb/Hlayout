# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Leftovers of deleted bonds and crossovers: balls, fingers, contact
squares and dielectric strips go; anything still in use stays."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.scripting import Session
from hlayout.scripting.orphans import find_leftovers, remove_leftovers


def _session():
    from hlayout.io.techfile import (load_bond_rules, load_dielectric_rules, load_route_rules,
                                     save_bond_rules, save_dielectric_rules, save_route_rules)
    s = Session.new("LEFT")
    s.new_cell("TOP")
    lib = s.library
    rr = load_route_rules(lib); rr["layer_a"] = 3; rr["layer_b"] = 5
    save_route_rules(lib, rr)
    br = load_bond_rules(lib); br.update(layer=59, die_pad_layers=[58])
    save_bond_rules(lib, br)
    dr = load_dielectric_rules(lib); dr["layer"] = 4
    save_dielectric_rules(lib, dr)
    lib.layers[59].name = "Chip_wire_Bond"
    cell = lib.cells["TOP"]
    # a bond with its balls and a finger at the far end
    cell.add_polygon(59, [(-50, -50), (50, -50), (50, 50), (-50, 50)])
    cell.add_polygon(59, [(1450, -50), (1550, -50), (1550, 50), (1450, 50)])
    cell.add_path(59, [(0, 0), (1500, 0)], 30)
    cell.add_polygon(3, [(1425, -75), (1575, -75), (1575, 75), (1425, 75)])
    # a crossover: COND1 track ends, contacts on both conductors, COND2
    # bridge, dielectric strip under it
    cell.add_path(3, [(5000, 0), (6000, 0)], 300)
    cell.add_path(3, [(8000, 0), (9000, 0)], 300)
    for x in (6000, 8000):
        cell.add_rectangle(3, x - 150, -150, x + 150, 150)
        cell.add_rectangle(5, x - 150, -150, x + 150, 150)
    cell.add_path(5, [(6000, 0), (8000, 0)], 300)
    cell.add_rectangle(4, 6450, -450, 7550, 450)
    s.use_cell("TOP")
    return s


def _find(cell, layer, kind):
    return [x for x in cell.shapes if x.layer == layer and type(x).__name__ == kind]


def test_nothing_in_use_is_a_leftover():
    s = _session()
    found = find_leftovers(s.library, "TOP")
    assert not any(found.values())


def test_deleted_bond_leaves_balls_and_finger_which_go():
    s = _session()
    cell = s.library.cells["TOP"]
    cell.shapes.remove(_find(cell, 59, "Path")[0])
    n = remove_leftovers(s.library, "TOP")
    assert n["balls"] == 2 and n["fingers"] == 1
    assert not [x for x in cell.shapes if x.layer == 59]
    assert len(_find(cell, 3, "Rectangle")) == 2                # crossover contacts stay


def test_deleted_bridge_leaves_contacts_and_strip_which_go():
    s = _session()
    cell = s.library.cells["TOP"]
    cell.shapes.remove(_find(cell, 5, "Path")[0])
    n = remove_leftovers(s.library, "TOP")
    assert n["contacts"] == 4 and n["strips"] == 1
    assert not [x for x in cell.shapes if x.layer in (4, 5)]
    assert len(_find(cell, 3, "Path")) == 2                     # the tracks stay
    assert len(_find(cell, 59, "Path")) == 1                    # the bond stays


def test_session_remove_leftovers_is_one_undo_step_and_dry_run():
    s = _session()
    cell = s.library.cells["TOP"]
    s.checkpoint()
    cell.shapes.remove(_find(cell, 5, "Path")[0])
    assert s.remove_leftovers(dry_run=True)["contacts"] == 4
    n0 = len(s.library.cells["TOP"].shapes)
    n = s.remove_leftovers()
    assert n["contacts"] == 4 and len(s.library.cells["TOP"].shapes) == n0 - 5
    s.undo()
    assert len(s.library.cells["TOP"].shapes) == n0


def test_delete_selected_takes_the_leftovers_with_it():
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    s0 = _session()
    try:
        app = App(s0.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        app.session.current_cell_name = "TOP"
        app.canvas.cell_name = "TOP"
        cv = app.canvas
        cell = app.session.library.cells["TOP"]
        bond = _find(cell, 59, "Path")[0]
        cv.selected = ("shape", bond)
        cv.delete_selected()
        assert not [x for x in cell.shapes if x.layer == 59]          # balls gone
        assert not [x for x in cell.shapes if x.layer == 3 and type(x).__name__ == "Polygon"]
        bridge = _find(cell, 5, "Path")[0]
        cv.selected = ("shape", bridge)
        cv.delete_selected()
        assert not [x for x in cell.shapes if x.layer in (4, 5)]
        assert len(_find(cell, 3, "Path")) == 2
        app.session.undo()                                               # one step back
        assert _find(app.session.library.cells["TOP"], 5, "Path")
    finally:
        app.destroy()


def test_leftovers_command():
    from hlayout.gui.commands import CommandInterpreter
    s = _session()
    cell = s.library.cells["TOP"]
    cell.shapes.remove(_find(cell, 59, "Path")[0])
    ci = CommandInterpreter(s, console=None)
    assert ci.run("LEFTOVERS LIST") == "leftovers: 2 balls, 1 finger"
    assert ci.run("LEFTOVERS") == "removed 2 balls, 1 finger"
    assert ci.run("LEFTOVERS") == "no leftovers"


def test_delete_crossover_takes_both_contacts_even_off_centre():
    """A bridge drawn by hand that ends on its contact square but not at
    the square's centre: Delete Crossover still takes the squares at both
    ends (both conductors) and the strip."""
    s = _session()
    cell = s.library.cells["TOP"]
    br = _find(cell, 5, "Path")[0]
    br.points = [(5900, 60), (8000, 60)]         # one end off-centre, both off-axis
    r = s.delete_crossover((7000, 60))
    assert r["kind"] == "cond2"
    assert not [x for x in cell.shapes if x.layer in (4, 5)]
    assert not _find(cell, 3, "Rectangle")
    assert len(_find(cell, 3, "Path")) == 2


def test_delete_crossover_keeps_a_contact_another_bridge_uses():
    s = _session()
    cell = s.library.cells["TOP"]
    cell.add_path(5, [(8000, 0), (8000, 2000)], 300)            # a 2nd bridge from (8000, 0)
    s.delete_crossover((7000, 0))
    left = sorted(tuple(x.bbox()) for x in cell.shapes if type(x).__name__ == "Rectangle"
                  and x.layer in (3, 5))
    assert left == [(7850, -150, 8150, 150)] * 2                # both squares at 8000 stay

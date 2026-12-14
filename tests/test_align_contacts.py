# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Crossover contacts on their tracks: Add Crossover snaps a clicked end
onto the copper, and Align Crossover Contacts (ALIGNXO) re-centres
contacts that sit a few um out of line, so no thin step of copper is left."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.shapes import Path, Rectangle
from hlayout.gui.commands import CommandInterpreter

from test_crossover import _board, _nets


def _contacts(cell, layer):
    return sorted(((x0 + x1) / 2, (y0 + y1) / 2)
                  for x0, y0, x1, y1 in (s.bbox() for s in cell.shapes
                                         if isinstance(s, Rectangle) and s.layer == layer
                                         and not s.pin))


def _bridge(cell):
    return [s for s in cell.shapes if isinstance(s, Path) and s.layer == 5]


def _one_crossover(off=(0, 0)):
    """Net A cut at x 4..8 mm with a bridge over net B; one contact pair
    moved by ``off``."""
    s = _board()
    s.add_crossover((4000, 5000), (8000, 5000), kind="cond2")
    c = s.cell
    for sh in c.shapes:
        if isinstance(sh, Rectangle) and not sh.pin and sh.layer in (3, 5):
            x0, y0, x1, y1 = sh.bbox()
            if abs((x0 + x1) / 2 - 8000) < 1:
                sh.points = [(x + off[0], y + off[1]) for x, y in sh.points]
    return s


def test_a_clean_crossover_needs_nothing():
    s = _one_crossover()
    r = s.align_contacts()
    assert r == {"aligned": [], "left": []}


def test_a_contact_off_its_tracks_goes_back_on_them():
    s = _one_crossover(off=(0, 40))                 # 40 um off the line of A
    r = s.align_contacts(dry_run=True)
    assert len(r["aligned"]) == 1 and not r["left"]
    assert (8000.0, 5040.0) in _contacts(s.cell, 5)  # dry run: nothing moved
    s.align_contacts()
    assert _contacts(s.cell, 5) == [(4000.0, 5000.0), (8000.0, 5000.0)]
    assert _contacts(s.cell, 3) == [(4000.0, 5000.0), (8000.0, 5000.0)]
    assert _nets(s) == []
    s.undo()                                         # one step
    assert (8000.0, 5040.0) in _contacts(s.cell, 5)


def test_a_track_beside_the_bridge_line_slides_onto_it():
    s = _board()
    c = s.cell
    # A comes in from the right with a corner: along x at y 5000 then down
    c.shapes[:] = [sh for sh in c.shapes if not (isinstance(sh, Path) and sh.layer == 3
                                                  and sh.points[0] == (600, 5000))]
    c.add_path(3, [(600, 5000), (4000, 5000)], 300)
    c.add_path(3, [(8000, 5060), (10000, 5060), (10000, 7000), (11400, 7000),
                   (11400, 5000)], 300)
    for x in (4000, 8000):
        c.add_rectangle(3, x - 150, 4850, x + 150, 5150)
        c.add_rectangle(5, x - 150, 4850, x + 150, 5150)
    c.add_path(5, [(4000, 5000), (8000, 5000)], 300)
    r = s.align_contacts()
    assert len(r["aligned"]) == 1 and not r["left"]
    t = [sh for sh in c.shapes if isinstance(sh, Path) and sh.layer == 3
         and tuple(sh.points[0]) == (8000, 5000)]
    assert t and [tuple(p) for p in t[0].points[:3]] == [(8000, 5000), (10000, 5000),
                                                         (10000, 7000)]


def test_a_track_that_doubles_back_on_the_contact_loses_the_fold():
    s = _one_crossover()
    c = s.cell
    a = [sh for sh in c.shapes if isinstance(sh, Path) and sh.layer == 3
         and tuple(sh.points[-1]) == (4000, 5000)][0]
    a.points = list(a.points[:-1]) + [(4100, 5000), (4000, 5000)]   # past and back
    r = s.align_contacts()
    assert len(r["aligned"]) == 1
    assert [tuple(p) for p in a.points][-2:] != [(4100, 5000), (4000, 5000)]
    assert tuple(a.points[-1]) == (4000, 5000)


def test_a_slanted_end_is_left_and_said():
    s = _one_crossover()
    br = _bridge(s.cell)[0]
    br.points = [(4000, 5000), (8000, 5030)]
    r = s.align_contacts()
    assert r["aligned"] == [] and any("slanted" in w for _x, _y, w in r["left"])


def test_add_crossover_over_an_sli_snaps_onto_the_track_end():
    """The SLI case (no track to cut): clicks a little off the two track
    ends still put the contacts dead on them."""
    s = _board()
    c = s.cell
    c.shapes[:] = [sh for sh in c.shapes
                   if not (isinstance(sh, Path) and sh.layer == 3 and sh.points[0] == (600, 5000))]
    c.add_path(3, [(600, 5000), (4000, 5000)], 300)
    c.add_path(3, [(8000, 5000), (11400, 5000)], 300)
    s.add_crossover((3990, 5060), (8030, 4950), kind="cond2")
    assert _contacts(c, 5) == [(4000.0, 5000.0), (8000.0, 5000.0)]
    assert [tuple(p) for p in _bridge(c)[0].points] == [(4000, 5000), (8000, 5000)]
    assert _nets(s) == []


def test_alignxo_command():
    s = _one_crossover(off=(0, 40))
    ci = CommandInterpreter(s, console=None)
    assert ci.run("ALIGNXO LIST") == "1 contact(s) to align"
    assert ci.run("ALIGNXO") == "1 contact(s) aligned"
    assert ci.run("ALIGNXO") == "every contact is on its tracks"

# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Crossovers drawn by hand (hlayout.scripting.crossover): a 2nd-conductor
bridge or a wire-bond jumper taking a track over another, and deleting one."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.errors import LayoutError
from hlayout.core.shapes import Path
from hlayout.io.techfile import (load_bond_rules, load_dielectric_rules, load_route_rules,
                                 save_bond_rules, save_dielectric_rules, save_route_rules)
from hlayout.scripting import Session

DIEL = 4


def _board(dielectric=True):
    """12 x 10 mm: net A along y = 5 mm, net B down x = 6 mm -- drawn
    straight through each other (a short where they cross)."""
    s = Session.new("XO")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    br = load_bond_rules(s.library)
    br.update(layer=59, width=25, pad=75, min_length=500, max_length=4000, die_pad_layers=[58])
    save_bond_rules(s.library, br)
    if dielectric:
        dr = load_dielectric_rules(s.library)
        dr["layer"] = DIEL
        save_dielectric_rules(s.library, dr)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    for pin, (x, y) in {"1": (600, 5000), "2": (11400, 5000),
                        "3": (6000, 600), "4": (6000, 9400)}.items():
        s.rect(3, x - 300, y - 300, x + 300, y + 300, pin=pin)
    s.set_net_names({"IO.1": "A", "IO.2": "A", "IO.3": "B", "IO.4": "B"})
    s.path(3, [(600, 5000), (11400, 5000)], 300)
    s.path(3, [(6000, 600), (6000, 9400)], 300)
    return s


def _nets(s):
    return sorted(frozenset(x["nets"]) for x in s.find_shorts(cell_name="TOP"))


def test_a_2nd_conductor_crossover_takes_a_over_b():
    s = _board()
    assert _nets(s) == [frozenset({"A", "B"})]
    r = s.add_crossover((4000, 5000), (8000, 5000), kind="cond2")
    assert r["kind"] == "cond2" and r["net"] in ("A", "A + B (SHORT)")
    assert _nets(s) == []                               # the short is gone
    c = s.cell
    bridge = [sh for sh in c.shapes if isinstance(sh, Path) and sh.layer == 5]
    assert len(bridge) == 1 and [tuple(p) for p in bridge[0].points] == [(4000, 5000), (8000, 5000)]
    strip = [sh for sh in c.shapes if sh.layer == DIEL]
    assert len(strip) == 1 and strip[0].datatype == s.DIELECTRIC_FILL_DATATYPE
    x0, y0, x1, y1 = strip[0].bbox()
    assert x0 < 6000 - 150 < 6000 + 150 < x1           # covers B where the bridge crosses
    tr = s.net_tracer(cell_name="TOP").trace_point(600, 5000)
    assert "IO.2" in tr.pins and "IO.3" not in tr.pins   # A joined end to end, not to B
    # delete it: the connection is open again, nothing of it left
    d = s.delete_crossover((6000, 5000))
    assert d["kind"] == "cond2" and d["removed"] >= 6
    assert not [sh for sh in c.shapes if sh.layer in (5, DIEL)]
    assert "IO.2" not in s.net_tracer(cell_name="TOP").trace_point(600, 5000).pins
    s.undo()
    assert len([sh for sh in s.cell.shapes if sh.layer == 5]) >= 1


def test_deleting_a_bent_crossover_takes_its_whole_dielectric_strip():
    """A strip shaped like a U where the bridge bends is wider than 3 mm
    overall, but still a strip: it goes with its bridge. A dielectric block
    drawn over an area stays."""
    from hlayout.core.shapes import Polygon
    s = _board()
    s.add_crossover((4000, 5000), (8000, 5000), kind="cond2")
    c = s.cell
    strip = [sh for sh in c.shapes if sh.layer == DIEL][0]
    fill = s.DIELECTRIC_FILL_DATATYPE
    c.shapes.remove(strip)
    c.shapes.append(Polygon(DIEL, [(5500, 3000), (5500, 6500), (9000, 6500), (9000, 3000),
                                   (8100, 3000), (8100, 5600), (6400, 5600), (6400, 3000)],
                            datatype=fill))
    c.shapes.append(Polygon(DIEL, [(0, 3000), (4100, 3000), (4100, 7000), (0, 7000)],
                            datatype=fill))           # under the bridge's end, 4 mm wide
    s.delete_crossover((6000, 5000))
    left = [sh for sh in c.shapes if sh.layer == DIEL]
    assert len(left) == 1 and left[0].bbox()[0] == 0     # only the 4 x 4 mm block


def test_a_wire_bond_jumper_takes_a_over_b_and_deletes():
    s = _board(dielectric=False)
    r = s.add_crossover((4500, 5000), (7500, 5000), kind="bond")
    assert r["kind"] == "bond" and r["length"] == 3000
    assert _nets(s) == []
    c = s.cell
    bonds = [sh for sh in c.shapes if isinstance(sh, Path) and sh.layer == 59]
    assert len(bonds) == 1
    d = s.delete_crossover((6000, 5000))
    assert d["kind"] == "bond"
    assert not [sh for sh in c.shapes if sh.layer == 59]
    assert not [sh for sh in c.shapes if sh.layer == 3 and not isinstance(sh, Path)
                and not getattr(sh, "pin", "") and sh.bbox()[2] - sh.bbox()[0] < 1000]


def test_a_jumper_outside_the_bond_lengths_or_too_near_other_copper_changes_nothing():
    s = _board(dielectric=False)
    n0 = [(sh.layer, sh.bbox()) for sh in s.cell.shapes]
    with pytest.raises(LayoutError, match="wire bond spans"):
        s.add_crossover((1500, 5000), (10500, 5000), kind="bond")     # 9 mm
    assert [(sh.layer, sh.bbox()) for sh in s.cell.shapes] == n0
    with pytest.raises(LayoutError, match="clearance"):
        s.add_crossover((5700, 5000), (6900, 5000), kind="bond")      # land on B
    assert [(sh.layer, sh.bbox()) for sh in s.cell.shapes] == n0


def test_a_crossover_can_make_an_unrouted_connection_pad_to_pad():
    """No track yet: click the two ends of the SLI and the 2nd-conductor
    crossover makes the connection, over net B's track."""
    s = _board()
    s.cell.shapes[:] = [sh for sh in s.cell.shapes
                        if not (isinstance(sh, Path) and sh.layer == 3
                                and [tuple(p) for p in sh.points] == [(600, 5000), (11400, 5000)])]
    assert "IO.2" not in s.net_tracer(cell_name="TOP").trace_point(600, 5000).pins
    r = s.add_crossover((600, 5000), (11400, 5000), kind="cond2")
    assert r["kind"] == "cond2"
    assert _nets(s) == []
    assert "IO.2" in s.net_tracer(cell_name="TOP").trace_point(600, 5000).pins


def test_a_crossover_never_joins_two_nets():
    s = _board()
    with pytest.raises(LayoutError):
        s.add_crossover((600, 5000), (6000, 9400), kind="cond2")   # net A to net B


def test_a_crossover_onto_copper_already_shorted_elsewhere_still_joins_its_net():
    """One side is net A shorted to net C somewhere else: a crossover from
    the other piece of A is still allowed -- the existing short is reported
    on its own, and this adds no new one."""
    s = _board()
    s.cell.shapes[:] = [sh for sh in s.cell.shapes
                        if not (isinstance(sh, Path) and sh.layer == 3
                                and [tuple(p) for p in sh.points] == [(600, 5000), (11400, 5000)])]
    s.rect(3, 300, 300, 900, 900, pin="9")                    # net C's pad...
    s.set_net_names({"IO.1": "A", "IO.2": "A", "IO.3": "B", "IO.4": "B", "IO.9": "C"})
    s.path(3, [(600, 600), (600, 5000)], 300)                 # ...shorted onto A's pad 1
    assert any(set(x["nets"]) == {"A", "C"} for x in s.find_shorts(cell_name="TOP"))
    s.add_crossover((600, 5000), (11400, 5000), kind="cond2")
    assert "IO.2" in s.net_tracer(cell_name="TOP").trace_point(600, 5000).pins

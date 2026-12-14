# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Schematic check: the schematic's netlist is the single source of truth;
every difference of the layout is reported (SCHCHECK, the SCHEMATIC DRC
rule, Session.check_schematic())."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.drc import DrcRule
from hlayout.gui.commands import CommandInterpreter
from hlayout.io.techfile import load_route_rules, save_route_rules
from hlayout.scripting import Session

NET = """(export (version "E")
  (components
    (comp (ref "U1") (value "PART"))
    (comp (ref "U2") (value "PART"))
    (comp (ref "U3") (value "PART"))
    (comp (ref "J1") (value "HDR")))
  (nets
    (net (code "1") (name "A") (node (ref "U1") (pin "1")) (node (ref "U2") (pin "1"))
         (node (ref "J1") (pin "1")))
    (net (code "2") (name "B") (node (ref "U1") (pin "2")) (node (ref "U2") (pin "2")))
    (net (code "3") (name "C") (node (ref "U2") (pin "3")) (node (ref "U3") (pin "1")))
    (net (code "4") (name "unconnected-(J1-Pin_2-Pad2)") (node (ref "J1") (pin "2")))))
"""


def _board(tmp_path, wrong=False, header=False):
    """U1, U2 (3 pads each) and a header with I/O pads 1, 2. A and B routed
    right; C not (U3 isn't placed); X1 placed but not in the schematic."""
    p = tmp_path / "t.net"
    p.write_text(NET)
    s = Session.new("SCH")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5)
    save_route_rules(s.library, rr)
    part = s.new_cell("PART")
    for i in range(3):
        part.add_rectangle(3, i * 1000 - 200, -200, i * 1000 + 200, 200, pin=str(i + 1))
    s.new_cell("TOP")
    s.sref("PART", (0, 0), label="U1")
    s.sref("PART", (0, 5000), label="U2")
    s.sref("PART", (8000, 0), label="X1")
    s.rect(3, -2200, 9800, -1800, 10200, pin="1")      # I/O pad 1
    s.rect(3, 1800, 9800, 2200, 10200, pin="2")        # I/O pad 2
    s.path(3, [(0, 0), (0, 5000)], 200)                # A: U1.1 - U2.1
    s.path(3, [(0, 5000), (-2000, 10000)], 200)        # A: to I/O pad 1
    s.path(3, [(1000, 0), (1000, 5000)], 200)          # B
    if header:
        s.path(3, [(1000, 5000), (2000, 10000)], 200)   # B onto I/O pad 2 (unconnected pin)
    if wrong:
        s.path(3, [(2000, 5000), (2000, 0)], 200)       # U2.3 (C) to U1.3 (no net)
        s.path(3, [(2000, 0), (1000, 0)], 200)          # ... and on to U1.2 (B): a short
    s.read_netlist(str(p), resistors=False)
    return s, str(p)


def _kinds(diffs):
    return sorted(d["kind"] for d in diffs)


def test_differences_are_listed(tmp_path):
    s, p = _board(tmp_path)
    d = s.check_schematic()
    k = _kinds(d)
    assert "PART MISSING" in k and any("U3" in x["message"] for x in d)
    assert "EXTRA PART" in k and any("X1" in x["message"] for x in d)
    assert "SHORT" not in k and "HEADER PIN" not in k
    # C: U2.3 is placed, U3 isn't -- nothing to join yet, so no open for it
    assert not any(x["kind"] == "OPEN" and x["message"].startswith("A") for x in d)


def test_a_short_is_reported_where_the_nets_meet(tmp_path):
    s, p = _board(tmp_path, wrong=True)
    d = s.check_schematic()
    shorts = [x for x in d if x["kind"] == "SHORT"]
    assert shorts and "B + C" in shorts[0]["message"] and shorts[0]["at"] is not None


def test_a_header_pin_wired_differently_is_a_header_pin_not_a_short(tmp_path):
    s, p = _board(tmp_path, header=True)
    d = s.check_schematic()
    assert not [x for x in d if x["kind"] == "SHORT"]
    hp = [x for x in d if x["kind"] == "HEADER PIN"]
    assert hp and "pin 2" in hp[0]["message"] and "unconnected" in hp[0]["message"]
    assert "B" in hp[0]["message"] and hp[0]["at"] is not None


def test_an_open_net_is_reported(tmp_path):
    s, p = _board(tmp_path)
    cell = s.library.cells["TOP"]
    cell.shapes[:] = [sh for sh in cell.shapes
                      if not (hasattr(sh, "points") and [tuple(q) for q in sh.points]
                              == [(1000, 0), (1000, 5000)])]
    d = s.check_schematic()
    op = [x for x in d if x["kind"] == "OPEN"]
    assert op and op[0]["message"].startswith("B: 2 piece(s)")


def test_stale_net_names_are_reported(tmp_path):
    s, p = _board(tmp_path)
    from hlayout.io.techfile import load_net_names
    names = load_net_names(s.library)
    names["U1.2"] = "OLD"
    s.set_net_names(names)
    d = s.check_schematic()
    assert any(x["kind"] == "WRONG NET NAME" and "U1.2" in x["message"] for x in d)


def test_it_is_a_drc_rule(tmp_path):
    s, p = _board(tmp_path, wrong=True)
    v = s.run_drc(rules=[DrcRule(kind="SCHEMATIC", layer_a=0, value=1.0, name="SCH")])
    msgs = [x.message for x in v]
    assert any(m.startswith("SCH: SHORT:") for m in msgs)
    assert any(m.startswith("SCH: PART MISSING:") for m in msgs)
    assert all(len(x.points) == 4 for x in v)


def test_no_netlist_is_one_clear_violation():
    s = Session.new("NONE")
    s.new_cell("TOP")
    v = s.run_drc(rules=[DrcRule(kind="SCHEMATIC", layer_a=0, value=1.0)])
    assert len(v) == 1 and "netlist" in v[0].message


def test_schcheck_command(tmp_path):
    s, p = _board(tmp_path)
    ci = CommandInterpreter(s, console=None)
    out = ci.run("SCHCHECK")
    assert out.startswith("2 difference(s) from the schematic (t.net)")
    assert "PART MISSING: U3" in out

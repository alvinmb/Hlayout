# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Optimised I/O pinout (Session.assign_io_pads / IOPADS)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")
pytest.importorskip("scipy")

from hlayout.io.techfile import load_net_names, load_route_rules, save_route_rules
from hlayout.scripting import Session


def _board():
    """Substrate with two dice: U1 on the left, U2 on the right; a header
    below the substrate bonded up to four pad sites along the bottom edge.
    The pinout puts U2's net on the leftmost pins and U1's on the right."""
    s = Session.new("IO")
    s.new_cell("DIE")
    s.rect(5, -200, -200, 200, 200, pin="1")
    s.new_cell("TOP")
    rr = load_route_rules(s.library); rr["layer_a"] = 3; rr["layer_b"] = 5; rr["boundary_layer"] = 57
    save_route_rules(s.library, rr)
    s.rect(57, 0, 0, 40000, 20000)                                   # substrate
    s.sref("DIE", (8000, 10000)).label = "U1"
    s.sref("DIE", (32000, 10000)).label = "U2"
    xs = [5000, 15000, 25000, 35000]
    for x in xs:
        s.path(60, [(x, -2000), (x, 1000)], 75)                       # header bond
    names = {"IO.1": "B", "IO.2": "B", "IO.3": "A", "IO.4": "A", "U1.1": "A", "U2.1": "B"}
    s.set_net_names(names)
    return s


def test_plan_puts_each_net_next_to_its_die():
    s = _board()
    p = s.assign_io_pads(apply=False)
    assert p["after"] < p["before"]
    by_pin = {st["pin"]: st["net"] for st in p["sites"]}
    assert by_pin["1"] == "A" and by_pin["2"] == "A" and by_pin["3"] == "B" and by_pin["4"] == "B"


def test_apply_draws_the_pads_and_renames(tmp_path):
    s = _board()
    out = tmp_path / "io_pinout.csv"
    s.assign_io_pads(csv_path=str(out))
    pads = sorted((sh.pin, sh.bbox()) for sh in s.library.cells["TOP"].shapes if getattr(sh, "pin", ""))
    assert [p for p, _b in pads] == ["1", "2", "3", "4"]
    x0, y0, x1, y1 = pads[0][1]
    assert (x1 - x0, y1 - y0) == (300, 600) and y0 < 1000 < y1        # long side inward, bond on it
    names = load_net_names(s.library)
    assert names["IO.1"] == "A" and names["IO.4"] == "B"
    assert out.read_text().splitlines()[0] == "header_pin,net,previous_net"


def test_iopads_command():
    pytest.importorskip("tkinter")
    from hlayout.gui.commands import CommandInterpreter
    from hlayout.scripting import ScriptConsole
    s = _board()
    out = CommandInterpreter(s, ScriptConsole(s)).run("IOPADS")
    assert out.startswith("I/O pinout plan:") and "4 pin(s) change" in out


def test_pad_size_comes_from_the_io_pad_rules():
    from hlayout.io.techfile import load_io_pad_rules, save_io_pad_rules
    s = _board()
    assert load_io_pad_rules(s.library) == {"width": 300, "length": 600, "bond_inset": 150,
                                            "edge_margin": 250}
    save_io_pad_rules(s.library, {"width": 400, "length": 1000, "bond_inset": 200})
    s.assign_io_pads()
    x0, y0, x1, y1 = next(sh.bbox() for sh in s.library.cells["TOP"].shapes if getattr(sh, "pin", "") == "1")
    assert (x1 - x0, y1 - y0) == (400, 1000)
    assert y0 == 1000 - 200                                          # bond lands 0.2 mm in
    s.assign_io_pads(pad_w=250, pad_l=500, bond_inset=100)           # per-call override
    x0, y0, x1, y1 = next(sh.bbox() for sh in s.library.cells["TOP"].shapes if getattr(sh, "pin", "") == "1")
    assert (x1 - x0, y1 - y0) == (250, 500) and y0 == 900


def test_io_pads_tab_saves_the_rules():
    tk = pytest.importorskip("tkinter")
    from hlayout.gui.app import App
    from hlayout.io.techfile import load_io_pad_rules
    s = _board()
    try:
        app = App(s.library)
    except tk.TclError as e:
        pytest.skip(f"no display available: {e}")
    try:
        frame = tk.Frame(app)
        apply = app._build_io_pad_form(frame)
        spins = [w for w in frame.winfo_children()[1].winfo_children() if w.winfo_class() == "TSpinbox"]
        spins[0].delete(0, "end"); spins[0].insert(0, "0.5")
        assert apply() is None
        assert load_io_pad_rules(app.session.library)["width"] == 500
        spins[2].delete(0, "end"); spins[2].insert(0, "9")
        assert "inset" in apply()
    finally:
        app.destroy()


def _sub_session():
    s = Session.new("EDGE")
    s.new_cell("TOP")
    rr = load_route_rules(s.library); rr["layer_a"] = 3; rr["layer_b"] = 5; rr["boundary_layer"] = 57
    save_route_rules(s.library, rr)
    return s


def _pads(s):
    return {sh.pin: sh.bbox() for sh in s.cell.shapes if getattr(sh, "pin", "") and sh.layer == 3}


def test_edge_pads_at_a_pitch_numbered_dip_style():
    s = _sub_session()
    s.rect(57, 0, 0, 37600, 17500)
    r = s.edge_io_pads(n=14, pitch=2540, pad_w=300, pad_l=600, edge_margin=250)
    assert r["pads"] == 28 and r["align"] == "pitch"
    p = _pads(s)
    assert p["1"][0] < p["14"][0] and p["1"][1] == 250 and p["1"][3] == 850     # bottom, L->R
    assert p["15"][0] > p["28"][0] and p["15"][3] == 17250                       # top, R->L
    assert abs((p["1"][0] + p["14"][2]) / 2 - 18800) <= 1                        # centred
    s.edge_io_pads(n=14, sides="B")                                              # re-run replaces
    assert len(_pads(s)) == 28
    with pytest.raises(Exception, match="at most"):
        s.edge_io_pads(n=20)


def test_edge_pads_follow_a_shaped_substrate_and_a_selected_cell():
    s = _sub_session()
    s.new_cell("SUB")
    s.polygon(57, [(0, 0), (20000, 0), (20000, 8000), (10000, 10000), (0, 8000)])
    s.use_cell("TOP")
    ref = s.sref("SUB", (1000, 1000))
    r = s.edge_io_pads(shape=ref, n=3, pitch=5000, sides="T", pad_w=300, pad_l=600,
                       edge_margin=250)
    p = _pads(s)
    assert r["pads"] == 3
    assert p["2"][3] == 11000 - 250                 # the peak, in TOP's coordinates
    assert p["1"][3] < p["2"][3] and p["3"][3] < p["2"][3]


def test_edge_pads_line_up_with_the_header_pins():
    s = _sub_session()
    s.new_cell("PKG")
    for i in range(4):
        s.rect(5, 2000 + i * 2540 - 100, -2000, 2000 + i * 2540 + 100, -1800, pin=str(i + 1))
        s.rect(5, 2000 + i * 2540 - 100, 12000, 2000 + i * 2540 + 100, 12200, pin=str(8 - i))
    s.use_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.sref("PKG", (0, 0))
    r = s.edge_io_pads()
    p = _pads(s)
    assert r["align"] == "header" and sorted(p, key=int) == [str(i) for i in range(1, 9)]
    assert (p["1"][0] + p["1"][2]) / 2 == 2000 and p["1"][1] == 250
    assert (p["8"][0] + p["8"][2]) / 2 == 2000 and p["8"][3] == 9750


def test_edge_pads_get_the_header_pins_nets():
    from hlayout.io.techfile import load_net_names
    s = _sub_session()
    s.rect(57, 0, 0, 37600, 17500)
    s.set_net_names({"J30.1": "VCC", "J30.2": "OUT", "U1.3": "OUT", "IO.2": "KEEP"})
    s.edge_io_pads(n=3, sides="B")
    names = load_net_names(s.library)
    assert names["IO.1"] == "VCC" and names["IO.2"] == "KEEP" and "IO.3" not in names


# --- optimize_io_pins: header pins from the SLI, before routing --------------------

def _sli_board():
    """12 x 8 mm, I/O pads 1..6 along the bottom (pin 1 left), R1 at the left
    with its pin 1 on net S -- which arrives on the far-right pin 5."""
    from hlayout.io.techfile import (load_resistor_geometry_rules, load_route_rules,
                                     save_resistor_geometry_rules, save_route_rules)
    s = Session.new("IOP")
    rr = load_route_rules(s.library); rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    g = load_resistor_geometry_rules(s.library); g["conductor_layer"] = 3
    save_resistor_geometry_rules(s.library, g)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 8000)
    for pin in range(1, 7):
        x = 1000 + (pin - 1) * 2000
        s.rect(3, x - 250, 300, x + 250, 900, pin=str(pin))
    s.generate_resistor(1500, 4000, 600, 1200, ref_des="R1", ink_rsh=1000)
    s.set_net_names({"IO.5": "S", "IO.3": "P", "R1.1": "S", "R1.2": "Q"})
    return s


def test_optimize_io_pins_moves_a_net_to_the_pin_nearest_its_copper():
    s = _sli_board()
    plan = s.optimize_io_pins(apply=False)
    moved = {c["net"]: c["pin"] for c in plan["changes"] if c["net"]}
    assert moved.get("S") in ("1", "2") and plan["after"] < plan["before"]
    assert next(p["net"] for p in s.header_pinout() if p["pin"] == "5") == "S"   # plan only
    s.optimize_io_pins()
    pins = {p["pin"]: p.get("net") for p in s.header_pinout()}
    assert pins.get(moved["S"]) == "S" and pins.get("5") in (None, "")
    assert pins.get("3") == "P"                       # nothing else to reach: stays
    assert s.optimize_io_pins(apply=False)["changes"] == []


def test_optimize_io_pins_leaves_locked_pins_alone():
    s = _sli_board()
    r = s.optimize_io_pins(locked=["5"])
    assert r["changes"] == []
    assert {p["pin"]: p.get("net") for p in s.header_pinout()}.get("5") == "S"


def test_a_locked_io_pad_is_kept_by_the_wizard_and_unlocks_again():
    s = _sub_session()
    s.rect(57, 0, 0, 37600, 17500)
    s.edge_io_pads(n=4, sides="B", pitch=2540, pad_w=300, pad_l=600, edge_margin=250)
    assert s.io_pad_pins() == ["1", "2", "3", "4"]
    before = _pads(s)["2"]
    assert s.lock_parts("IO.2") == ["IO.2"]
    with pytest.raises(Exception, match="no placed part"):
        s.lock_parts("IO.9")
    r = s.edge_io_pads(n=4, sides="B", pitch=2540, pad_w=300, pad_l=600, edge_margin=1000)
    assert r["skipped"] == {"2": "locked"}
    p = _pads(s)
    assert p["2"] == before and p["1"][1] == 1000          # pad 2 kept, the rest redrawn
    assert s.unlock_parts("IO.2") == []
    assert s.lock_parts("*") == []                         # "*" is the placed parts only
    assert s.lock_parts("IO.*") == ["IO.1", "IO.2", "IO.3", "IO.4"]
    assert s.unlock_parts("IO.*") == []
    s.edge_io_pads(n=4, sides="B", pitch=2540, pad_w=300, pad_l=600, edge_margin=1000)
    assert _pads(s)["2"][1] == 1000


def test_the_header_pins_follow_an_optimised_or_swapped_pinout():
    """Optimise / Swap rename IO.<pin>; the header's own pins (J1.<pin>, from
    the netlist) follow, so each header pin is on its I/O pad's net -- not
    left on the old pin, where its SLI ran off to the nearest copper."""
    from hlayout.io.techfile import load_net_names
    s = _sli_board()
    s.new_cell("HDR")
    s.rect(58, -50, -50, 50, 50, pin="1")
    s.use_cell("TOP")
    s.sref("HDR", (6000, -1000)).label = "J1"
    names = load_net_names(s.library)
    names.update({"J1.5": "S", "J1.3": "P"})
    s.set_net_names(names)
    moved = {c["net"]: c["pin"] for c in s.optimize_io_pins()["changes"] if c["net"]}
    n = load_net_names(s.library)
    assert n[f"J1.{moved['S']}"] == "S"
    assert n["J1.5"].startswith("unconnected")
    s.swap_header_pins("3", "4")
    n = load_net_names(s.library)
    assert n["J1.4"] == "P" and n["J1.3"].startswith("unconnected")

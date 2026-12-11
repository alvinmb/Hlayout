# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.errors import LayoutError
from hlayout.core.library import Library
from hlayout.core.shapes import Text
from hlayout.gui.commands import CommandInterpreter
from hlayout.io.techfile import save_topview_settings
from hlayout.scripting import Session
from hlayout.scripting.assembly import save_assembly_settings
from hlayout.scripting.package_drawing import (find_package_cell, load_package_settings,
                                               package_pins)


def _session():
    """A 20-pin, 2-row package (10 per side, 2.54 pitch, rows 22.86 apart)
    with round pins, placed in TOP."""
    lib = Library("PKGTEST")
    pin = lib.new_cell("PIN_ROUND")
    pin.add_circle(63, (0, 0), 316)
    pin.add_circle(63, (0, 0), 806)
    pkg = lib.new_cell("20_PIN_pkg")
    pkg.add_rectangle(61, 0, 0, 29000, 28000)
    pkg.add_rectangle(61, 1000, 1000, 28000, 27000)
    for i in range(10):
        x = 3000 + i * 2540
        a = pkg.add_sref("PIN_ROUND", (x, 2570))
        a.pin = str(i + 1)
        b = pkg.add_sref("PIN_ROUND", (x, 25430))
        b.pin = str(20 - i)
    top = lib.new_cell("TOP")
    top.add_rectangle(0, 2000, 2000, 27000, 26000)
    top.add_sref("20_PIN_pkg", (0, 0))
    lib.top_cell_name = "TOP"
    s = Session(lib)
    s.use_cell("TOP")
    save_topview_settings(lib, {"result_layer": 50})
    return s


def _texts(lib, cell):
    return [sh.text for sh in lib.cells[cell].shapes if isinstance(sh, Text)]


def test_finds_package_and_pins():
    s = _session()
    lib = s.library
    assert find_package_cell(lib, "TOP") == "20_PIN_pkg"
    pins = package_pins(lib, "20_PIN_pkg")
    assert [p["num"] for p in pins] == list(range(1, 21))
    assert pins[0]["centre"] == (3000.0, 2570.0)
    assert abs(pins[0]["dia_min"] - 632) < 5


def test_drawing_has_sheet_views_table_and_facts():
    s = _session()
    r = s.generate_package_drawing(markings=["HL-TEST-01", "YYWW"], title="TEST", dwg_no="P1")
    lib = s.library
    assert r["cell"] == "PKGDWG" and r["package"] == "20_PIN_pkg"
    assert {x.cell_name for x in lib.cells["PKGDWG"].srefs} == {"PKG_SHEET", "PKG_VIEW",
                                                               "PKG_PINTABLE"}
    f = r["facts"]
    assert f["length_mm"] == 29.0 and f["width_mm"] == 28.0 and f["pins"] == 20
    assert f["pitch_mm"] == pytest.approx(2.54)      # on the side view
    view = _texts(lib, "PKG_VIEW")
    for t in ("TOP VIEW", "SIDE VIEW", "HL-TEST-01", "YYWW", "29.00", "28.00", "2.54"):
        assert t in view, t
    # the pins are under the lid: no pin numbers or row spacing on the top view
    assert "20" not in view and "22.86" not in view
    assert any(t.startswith("SCALE ") for t in _texts(lib, "PKGDWG"))
    assert any("TITLE: TEST" in t for t in _texts(lib, "PKG_SHEET"))
    view_ref = [x for x in lib.cells["PKGDWG"].srefs if x.cell_name == "PKG_VIEW"][0]
    assert view_ref.magnification in (1.0, 2.0, 2.5, 4.0, 5.0, 10.0)


def test_drawing_fits_inside_frame():
    s = _session()
    s.generate_package_drawing(size="A4")
    lib = s.library
    sx0, sy0, sx1, sy1 = lib.cell_bbox("PKG_SHEET")
    for ref in lib.cells["PKGDWG"].srefs:
        if ref.cell_name == "PKG_SHEET":
            continue
        x0, y0, x1, y1 = lib.cell_bbox(ref.cell_name)
        m, (ox, oy) = ref.magnification, ref.origin
        assert ox + x0 * m >= sx0 and ox + x1 * m <= sx1, ref.cell_name
        assert oy + y0 * m >= sy0 and oy + y1 * m <= sy1, ref.cell_name


def test_pin_functions_shared_with_assembly():
    s = _session()
    lib = s.library
    save_assembly_settings(lib, {"pin_functions": {1: "VCC", 20: "GND"}}, remember=False)
    r = s.generate_package_drawing()
    assert r["pin_functions_from"] == "assembly drawing"
    texts = _texts(lib, "PKG_PINTABLE")
    assert "VCC" in texts and "GND" in texts


def test_side_view_off_and_settings_saved():
    s = _session()
    s.generate_package_drawing(side_view=False, body_height_mm=5.0)
    st = load_package_settings(s.library)
    assert st["side_view"] is False and st["body_height_mm"] == 5.0
    s.generate_package_drawing()
    assert "SIDE VIEW" not in _texts(s.library, "PKG_VIEW")


def test_no_package_is_an_error():
    s = _session()
    lib = s.library
    lib.cells["TOP"].srefs[:] = []
    with pytest.raises(LayoutError):
        s.generate_package_drawing()


def test_one_undo_step():
    s = _session()
    s.generate_package_drawing()
    assert "PKGDWG" in s.library.cells
    s.undo()
    assert "PKGDWG" not in s.library.cells


def test_pkgdraw_command():
    s = _session()
    ci = CommandInterpreter(s, console=None)
    msg = ci.run('PKGDRAW marking=ABC|1234 body=3 pinlen=4')
    assert "PKGDWG" in msg and "29 x 28 mm" in msg
    assert "ABC" in _texts(s.library, "PKG_VIEW")
    assert ci.run("PKGDRAW bogus=1").startswith("error")


def test_pins_shown_on_request():
    s = _session()
    r = s.generate_package_drawing(pin_outlines=True, pin_numbers=True)
    view = _texts(s.library, "PKG_VIEW")
    assert "1" in view and "20" in view and "22.86" in view
    assert r["facts"]["row_spacing_mm"] == pytest.approx(22.86)

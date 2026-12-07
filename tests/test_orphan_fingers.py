# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Orphan bond fingers -- a finger whose wire bond is gone and that no
copper touches -- are found, and Fan Out Die Bonds takes them off."""
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest.importorskip("shapely")

from hlayout.core.shapes import Path  # noqa: E402
from hlayout.io.techfile import load_bond_rules  # noqa: E402
from hlayout.scripting import Session  # noqa: E402
from hlayout.scripting import fanout as FO  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
OPAMP = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_op_amp_C&W", "op_amp_C&W.gds")


@pytest.fixture
def board(tmp_path):
    if not os.path.isfile(OPAMP):
        pytest.skip("op_amp example not present")
    dst = tmp_path / "op_amp.gds"
    shutil.copy(OPAMP, dst)
    if os.path.isfile(OPAMP + ".hlaux"):
        shutil.copy(OPAMP + ".hlaux", str(dst) + ".hlaux")
    s = Session.open_design(str(dst))
    s.unroute()
    return s


def _a_finger_and_its_bond(s):
    name = s.current_cell_name
    cell = s.library.get_cell(name)
    blay = int(load_bond_rules(s.library)["layer"])
    la, lb = s._route_layers()
    for w in cell.shapes:
        if not (isinstance(w, Path) and w.layer == blay and len(w.points) == 2):
            continue
        for p in w.points:
            for f in cell.shapes:
                if f.layer in (la, lb) and not isinstance(f, Path) and not getattr(f, "pin", ""):
                    x0, y0, x1, y1 = f.bbox()
                    if x0 <= p[0] <= x1 and y0 <= p[1] <= y1:
                        return f, w, p
    pytest.skip("no bonded finger here")


def test_a_finger_whose_bond_is_deleted_is_an_orphan_and_fan_out_removes_it(board):
    s, name = board, board.current_cell_name
    before = {id(x) for x in FO.orphan_fingers(s, name)}
    f, w, p = _a_finger_and_its_bond(s)
    assert id(f) not in before                       # bonded: not an orphan
    mid = tuple((a + b) / 2 for a, b in zip(*w.points))
    s.delete_wire_bond(mid)
    # Delete Wire Bond takes a finger nothing else uses with it; one a
    # track runs to stays -- an orphan, which Fan Out removes
    now = FO.orphan_fingers(s, name)
    gone_with_bond = all(x is not f for x in s.library.get_cell(name).shapes)
    assert gone_with_bond or any(x is f for x in now)
    r = s.fan_out_die_bonds()
    assert gone_with_bond or r["orphans_removed"] >= 1
    assert FO.orphan_fingers(s, name) == []
    assert all(x is not f for x in s.library.get_cell(name).shapes)


def test_fingers_with_a_bond_or_a_track_are_kept(board):
    s, name = board, board.current_cell_name
    f, _w, _p = _a_finger_and_its_bond(s)
    assert all(x is not f for x in FO.orphan_fingers(s, name))
    x0, y0, x1, y1 = f.bbox()
    s.library.get_cell(name).add_path(f.layer, [((x0 + x1) // 2, (y0 + y1) // 2),
                                                ((x0 + x1) // 2 + 3000, (y0 + y1) // 2)], 200)
    s.delete_wire_bond(tuple((a + b) / 2 for a, b in zip(*_w.points)))
    assert all(x is not f for x in FO.orphan_fingers(s, name))   # a track still uses it

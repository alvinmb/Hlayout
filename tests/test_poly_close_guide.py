# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Polygon closing guide: drawing a horizontal edge shows the vertical
through the first vertex (and a vertical edge the horizontal), and the
cursor snaps onto it, so the closing edge comes out square."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_arrow_bonds import _canvas_class  # noqa: E402


@pytest.fixture
def cv():
    lc = _canvas_class()

    class F:
        pass
    for n in ("_close_guide", "_close_magnet", "_next_draw_point", "_constrain_to_ortho"):
        setattr(F, n, lc.__dict__[n])
    f = F()
    f.CLOSE_GUIDE_PX = lc.CLOSE_GUIDE_PX
    f.draw_mode, f.scale, f.ortho_enabled, f.snap_enabled, f.snap_dbu = "poly", 0.1, True, True, 50
    f._snap = lambda x, y: (round(x / 50) * 50, round(y / 50) * 50)
    f._pad_under = lambda x, y: None                 # no pads to snap to here
    return f


def test_a_leftward_edge_shows_the_vertical_through_the_first_vertex(cv):
    cv._pending_points = [(0, 0), (0, 1000), (2000, 1000)]
    assert cv._close_guide((500, 1000)) == ("x", 0, (0, 1000))
    cv._pending_points = [(0, 0), (2000, 0)]          # then up: the horizontal
    assert cv._close_guide((2000, 800)) is None       # first vertex already on this x
    cv._pending_points = [(0, 0), (2000, 0), (2000, 1000)]
    assert cv._close_guide((800, 1000)) == ("x", 0, (0, 1000))
    assert cv._close_guide((800, 1300)) is None       # not square: no guide


def test_the_cursor_snaps_onto_the_closing_corner(cv):
    cv._pending_points = [(0, 0), (2000, 0), (2000, 1000)]
    assert cv._next_draw_point(60, 1000) == (0, 1000)     # 60 DBU = 6 px off: pulled on
    assert cv._next_draw_point(300, 1000) == (300, 1000)  # 30 px off: left alone
    cv.ortho_enabled = False
    assert cv._next_draw_point(40, 1010) == (0, 1000)


def test_no_guide_for_other_tools_or_the_first_edge(cv):
    cv._pending_points = [(0, 0)]
    assert cv._close_guide((900, 0)) is None
    cv.draw_mode = "path"
    cv._pending_points = [(0, 0), (2000, 0), (2000, 1000)]
    assert cv._close_guide((800, 1000)) is None

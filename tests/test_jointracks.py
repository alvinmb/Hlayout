# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Join Track Segments (hlayout.scripting.jointracks): router pieces laid
end to end become one Path."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from hlayout.core.shapes import Path
from hlayout.io.techfile import load_route_rules, save_route_rules
from hlayout.scripting import Session
from hlayout.scripting.jointracks import join_pts


def _board():
    s = Session.new("JT")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 20000, 10000)
    return s


def _tracks(s):
    return [sh for sh in s.cell.shapes if isinstance(sh, Path) and sh.layer == 3]


def test_join_pts_meets_at_the_corner_or_runs_straight_on():
    assert join_pts([(0, 0), (1000, 0)], [(1000, 0), (1000, 900)], 150) == \
        [(0, 0), (1000, 0), (1000, 900)]
    assert join_pts([(0, 0), (996, 0)], [(1000, 0), (3000, 0)], 150) == [(0, 0), (3000, 0)]
    assert join_pts([(0, 0), (1060, 0)], [(1000, 20), (1000, 900)], 150) == \
        [(0, 0), (1000, 0), (1000, 900)]                 # overshoot: the real corner
    assert join_pts([(0, 0), (1000, 0)], [(1400, 0), (2000, 0)], 150) is None


def test_pieces_end_to_end_become_one_track_and_undo_puts_them_back():
    s = _board()
    s.path(3, [(1000, 1000), (5000, 1000)], 300, cap="round")
    s.path(3, [(5000, 1000), (5000, 4000)], 300, cap="round")
    s.path(3, [(5004, 4000), (9000, 4000), (9000, 6000)], 300, cap="round")
    r = s.join_tracks()
    assert r["joined"] == 2 and r["after"] == 1
    t = _tracks(s)
    assert [tuple(p) for p in t[0].points] in (
        [(1000, 1000), (5000, 1000), (5000, 4000), (9000, 4000), (9000, 6000)],
        [(9000, 6000), (9000, 4000), (5000, 4000), (5000, 1000), (1000, 1000)])
    s.undo()
    assert len(_tracks(s)) == 3


def test_a_branch_is_left_alone():
    s = _board()
    s.path(3, [(1000, 1000), (5000, 1000)], 300, cap="round")
    s.path(3, [(5000, 1000), (9000, 1000)], 300, cap="round")
    s.path(3, [(5000, 1000), (5000, 5000)], 300, cap="round")
    assert s.join_tracks()["joined"] == 0
    assert len(_tracks(s)) == 3


def test_different_widths_are_not_joined():
    s = _board()
    s.path(3, [(1000, 1000), (5000, 1000)], 300, cap="round")
    s.path(3, [(5000, 1000), (9000, 1000)], 500, cap="round")
    assert s.join_tracks()["joined"] == 0


def test_a_joined_corner_adds_no_copper_so_it_joins_even_near_another_net():
    """Corners are stroked round (as printed): two round-ended legs and the
    joined track are the same copper, so a pad just off the outside corner
    is no reason to keep them apart."""
    from hlayout.core.maskops import shape_to_shapely
    s = _board()
    s.path(3, [(1000, 1000), (5000, 1000)], 300, cap="round")
    s.path(3, [(5000, 1000), (5000, 4000)], 300, cap="round")
    s.rect(3, 5180, 700, 5400, 820)       # another net's pad off the outside corner
    before = [shape_to_shapely(t) for t in _tracks(s)]
    assert s.join_tracks()["joined"] == 1
    after = shape_to_shapely(_tracks(s)[0])
    from shapely.ops import unary_union
    assert after.symmetric_difference(unary_union(before)).area < 50

def test_no_more_than_200_points():
    s = _board()
    pts = []                               # 259 two-point zig-zag pieces
    for i in range(260):
        pts.append((100 + i * 60, 1000 if i % 2 == 0 else 1600))
    for a, b in zip(pts, pts[1:]):
        s.path(3, [a, b], 30, cap="round")
    s.join_tracks()
    assert all(len(t.points) <= 200 for t in _tracks(s))
    assert len(_tracks(s)) >= 2

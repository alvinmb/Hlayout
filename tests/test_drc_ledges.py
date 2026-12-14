# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""MIN_WIDTH: a ledge where two shapes of one conductor meet slightly out
of line (a crossover contact a few um off its track) is not a violation;
a narrow track, a small pad and a narrow neck still are."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")

from shapely.geometry import LineString, box

from hlayout.core.drc import DrcRule, _check_min_width

RULE = DrcRule(kind="MIN_WIDTH", layer_a=3, value=300.0, name="w")


def _area(v):
    return sum(g.area for g in v)


def test_contact_square_off_its_track_is_not_a_violation():
    track = LineString([(0, 0), (0, 3000)]).buffer(150, cap_style="round")
    square = box(-150 - 20, 3000 - 150, 150 - 20, 3000 + 150)      # 20 um off line
    assert _check_min_width(RULE, [track, square]) == []


def test_track_ending_part_way_across_a_pad_is_not_a_violation():
    track = LineString([(0, 0), (0, 2000)]).buffer(150, cap_style="flat")
    pad = box(-160, 2000, 160, 2600)                                  # 10 um wider each side
    assert _check_min_width(RULE, [track, pad]) == []


def test_narrow_track_is_still_a_violation():
    track = LineString([(0, 0), (3000, 0)]).buffer(100, cap_style="flat")   # 200 wide
    assert _area(_check_min_width(RULE, [track])) > 0


def test_narrow_neck_between_two_pads_is_still_a_violation():
    a = box(0, 0, 1000, 1000)
    b = box(1400, 0, 2400, 1000)
    neck = box(1000, 480, 1400, 520)                                 # 40 um wide, 400 long
    v = _check_min_width(RULE, [a, b, neck])
    assert _area(v) >= 0.9 * neck.area


def test_small_pad_on_its_own_is_still_a_violation():
    finger = box(0, 0, 150, 150)
    assert _area(_check_min_width(RULE, [finger])) > 0

# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Capacity-mesh routability scorer (hlayout.scripting.capacity_mesh) and
its section in the routability check."""
import copy
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")
pytest.importorskip("scipy")

import numpy as np

from hlayout.scripting import capacity_mesh as CM
from hlayout.scripting import hybridroute as H
from hlayout.scripting import pathfinder as PF
from hlayout.scripting.routability import check

import test_shape_router as T


def _maps(s, layers=2):
    d, m = H.export_design(s, layers=layers, keep_existing=False)
    M = PF.route(copy.deepcopy(d), _maps_only=True, local_dielectric=m["local_diel"] >= 0,
                 cond2_keepouts=m.get("local_keepouts"))
    return d, m, M


def test_rects_cover_the_free_cells_once():
    free = np.ones((30, 45), bool)
    free[10:20, 15] = False                       # a wall with gaps above and below
    free[0, :] = False
    rects, lab = CM._rects(free, max_side=12)
    assert ((lab >= 0) == free).all()
    area = sum((j1 - j0) * (i1 - i0) for j0, i0, j1, i1 in rects)
    assert area == int(free.sum())
    assert all(j1 - j0 <= 12 and i1 - i0 <= 12 for j0, i0, j1, i1 in rects)


def test_open_board_is_few_regions_with_ports():
    s = T._cross_board(dielectric=True)
    _d, _m, M = _maps(s)
    mesh = CM.build_mesh(M, 100.0)
    assert 0 < mesh["R"] < 400
    assert len(mesh["ports"]) > 0 and (mesh["cap"] >= 1).all()


def test_crossing_nets_with_a_dielectric_all_route():
    s = T._cross_board(dielectric=True)
    _d, _m, M = _maps(s)
    r = CM.score(M)
    assert r["predicted"] == r["connections"]
    assert r["illegal"] == 0


def test_crossing_nets_without_a_dielectric_lose_one():
    s = T._cross_board(dielectric=False)
    _d, _m, M = _maps(s)
    r = CM.score(M)
    assert r["predicted"] == r["connections"] - 1
    assert any("crossover" in f["why"] for f in r["failed"])


@pytest.mark.parametrize("seed", range(3))
def test_score_is_repeatable_and_close_to_pathfinder(seed):
    s = T._random_board(seed)
    d, m, M = _maps(s)
    a, b = CM.score(M), CM.score(M)
    assert (a["predicted"], a["overflow"], a["illegal"]) == (b["predicted"], b["overflow"], b["illegal"])
    pf = PF.route(copy.deepcopy(d), local_dielectric=m["local_diel"] >= 0,
                  cond2_keepouts=m.get("local_keepouts"))
    assert abs(a["predicted"] - pf["stats"]["routed"]) <= max(2, pf["stats"]["connections"] // 4)


def test_check_adds_the_predicted_route_section():
    s = T._cross_board(dielectric=False)
    rep = check(s, mesh=True)
    assert rep["predicted"] is not None and rep["predicted"] < rep["connections"]
    rows = rep["sections"][0]["rows"]
    assert any(r["item"] == "Predicted route" for r in rows)
    assert any(r["item"].endswith("predicted unrouted") and r["box"] for r in rows)
    assert "predicted to route" in rep["headline"]


def test_check_without_mesh_is_unchanged():
    s = T._cross_board(dielectric=True)
    rep = check(s)                                  # off by default
    assert rep["predicted"] is None and rep["mesh_failed"] == []
    assert not any(r["item"] == "Predicted route" for r in rep["sections"][0]["rows"])

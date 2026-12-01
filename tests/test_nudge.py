# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Part locks and the router's nudge pass (scripting.nudge): a gap a hair
too narrow for a track is opened by moving the unlocked parts either side;
locked parts never move; the move cap holds; the nudged board routes."""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")
pytest.importorskip("scipy")

import test_shape_router as T


def test_lock_unlock_and_listing():
    s = T._random_board(1)
    refs = sorted(r.label for r in s.library.get_cell("TOP").srefs if r.label)
    assert refs
    assert s.lock_parts(refs[0]) == [refs[0]]
    assert s.locked_parts() == {refs[0]}
    assert set(s.lock_parts("*")) == set(refs)
    assert s.unlock_parts(refs[0]) == sorted(set(refs) - {refs[0]}, key=lambda r: (len(r), r))
    assert s.unlock_parts() == [] and s.locked_parts() == set()
    with pytest.raises(Exception):
        s.lock_parts("NOPE99")


def _design(gap=850.0):
    """Two pads of net N either side of a wall of two chip parts whose gap is
    ``gap`` um (a 300 um track needs 900 between foreign pads)."""
    def chip(ref, cy, h, na, nb):
        return {"refdes": ref, "kind": "CHIP", "centre": {"x": 5000, "y": cy}, "rotation": "R0",
                "bodyLengthUm": 400, "bodyWidthUm": h, "keepoutUm": 0, "obstacleLayers": ["COND1"],
                "pinA": {"net": na, "position": {"x": -500, "y": 0}, "widthUm": 600, "heightUm": h,
                         "layer": "COND1"},
                "pinB": {"net": nb, "position": {"x": 500, "y": 0}, "widthUm": 600, "heightUm": h,
                         "layer": "COND1"}}
    top = 6000.0
    end = 800.0                              # 550 um from the edge: no track round the end
    h1 = 3000.0 - gap / 2 - end
    return {
        "schemaVersion": 1, "name": "t",
        "substrate": {"technology": "THICK_FILM", "material": "96% alumina", "widthUm": 10000,
                      "heightUm": int(top)},
        "stack": {"layers": [{"name": "COND1", "kind": "CONDUCTOR"}]}, "dies": [], "wires": [],
        "rules": {"conductor": {"minLineUm": 300, "minSpaceUm": 300, "edgeClearanceUm": 250,
                                "windowMinUm": 600, "windowEnclosureUm": 0},
                  "bondWire": {"minLengthUm": 300, "maxLengthUm": 5000, "dieToFingerMinUm": 0,
                               "dieToFingerMaxUm": 5000, "maxAngleDeg": 45.0},
                  "jumper": {"minLengthUm": 500, "maxLengthUm": 3000},
                  "pads": {"fingerWidthUm": 300, "fingerLengthUm": 400, "jumperLandUm": 300}},
        "routing": {"routingLayers": ["COND1"], "jumpersAllowed": False, "maxJumpers": 0,
                    "jumperCost": 50.0, "crossoverCost": 10.0, "gridUm": 0, "orthogonal": True,
                    "ripupPasses": 0, "netWidths": {}, "fixedTraces": [], "fixedJoins": [],
                    "connected": [], "directions": [], "netWindows": {}, "keepouts": {}},
        "components": [chip("C1", end + h1 / 2, h1, "P", "Q"),
                       chip("C2", top - end - h1 / 2, h1, "R", "S")],
        "substratePads": [
            {"id": "A", "net": "N", "role": "EXTERNAL", "position": {"x": 1000, "y": 3000},
             "widthUm": 600, "heightUm": 600, "layer": "COND1"},
            {"id": "B", "net": "N", "role": "EXTERNAL", "position": {"x": 9000, "y": 3000},
             "widthUm": 600, "heightUm": 600, "layer": "COND1"}]}


def test_nudge_opens_a_gap_a_hair_too_narrow():
    from hlayout.scripting import nudge as NG
    d = _design(850.0)
    r = NG.blockers(d, "N", "A", "B")
    assert r is not None and r["hits"]                  # through the gap, into both halos
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}])
    assert set(pl["moves"]) <= {"C1", "C2"} and pl["moves"]
    # moved apart (C1 down, C2 up) by at least the 50 um shortfall in total
    dy1 = pl["moves"].get("C1", (0, 0))[1]
    dy2 = pl["moves"].get("C2", (0, 0))[1]
    assert dy1 <= 0 <= dy2 and dy2 - dy1 >= 50


def test_nudge_never_moves_a_locked_part():
    from hlayout.scripting import nudge as NG
    d = _design(850.0)
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}], locked={"C1"})
    assert "C1" not in pl["moves"] and pl["moves"].get("C2", (0, 0))[1] >= 50
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}], locked={"C1", "C2"})
    assert not pl["moves"]


def test_nudge_respects_the_move_cap():
    from hlayout.scripting import nudge as NG
    d = _design(500.0)                                  # 400 um short
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}], locked={"C1"}, max_move=200)
    assert not pl["moves"]


def test_nudged_design_routes():
    import copy
    from hlayout.scripting import nudge as NG
    from hlayout.scripting import pathfinder as PF
    d = _design(850.0)
    assert PF.route(copy.deepcopy(d), local_dielectric=False, iterations=5)["unrouted"]
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}])
    for c in d["components"]:
        dx, dy = pl["moves"].get(c["refdes"], (0, 0))
        c["centre"]["x"] += dx
        c["centre"]["y"] += dy
    r = PF.route(d, local_dielectric=False, iterations=5)
    assert not r["unrouted"], r["unrouted"]


def test_nudge_never_opens_a_way_between_two_connected_parts():
    """A track between two parts that are wired to each other would cut that
    link: the gap is left alone."""
    from hlayout.scripting import nudge as NG
    d = _design(850.0)
    d["components"][1]["pinA"]["net"] = "P"           # C2.A on C1.A's net
    pl = NG.plan(d, [{"net": "N", "from": "A", "to": "B"}])
    assert not pl["moves"] and any("connected" in w for w in pl["why"])


# --- bond fingers slide on their own -------------------------------------------

def _fanned_die():
    from test_fanout import _die_board
    s = _die_board()
    s.fan_out_die_bonds(fit=False)
    return s


def _finger_of(s, key):
    from hlayout.scripting import bondfit as BF
    from hlayout.io.techfile import load_bond_rules
    br = load_bond_rules(s.library)
    _d, items, _b = BF._bond_items(s, s.cell, [58], int(br["layer"]), set(s._route_layers()))
    return next(it for it in items if f"F_{it['die']}_{it['pin']}" == key)


def test_slide_fingers_moves_the_finger_bond_end_and_ball_not_the_die():
    from hlayout.scripting import bondfit as BF
    s = _fanned_die()
    it = _finger_of(s, "F_U1_7")
    fb = it["finger"].bbox()
    pad_end = tuple(it["bond"].points[it["k"]])
    land = tuple(it["bond"].points[1 - it["k"]])
    others = {id(sh): sh.bbox() for sh in s.cell.shapes if sh is not it["finger"]
              and sh is not it["bond"] and sh is not it["ball"]}
    r = BF.slide_fingers(s, s.current_cell_name, {"F_U1_7": (200, -100)})
    assert r["moved"] == ["F_U1_7"]
    nb = it["finger"].bbox()
    assert (nb[0] - fb[0], nb[1] - fb[1]) == (200, -100)
    assert tuple(it["bond"].points[it["k"]]) == pad_end            # die end stays
    assert tuple(it["bond"].points[1 - it["k"]]) == (land[0] + 200, land[1] - 100)
    assert all(sh.bbox() == bb for sh in s.cell.shapes if id(sh) in others
               for bb in [others[id(sh)]])


def test_apply_slides_a_finger_key_and_the_reverse_puts_it_back():
    from hlayout.scripting import nudge as NG
    s = _fanned_die()
    it = _finger_of(s, "F_U1_2")
    fb = it["finger"].bbox()
    r = NG.apply(s, s.current_cell_name, {"F_U1_2": (-150.0, 0.0)})
    assert r["fingers"] == ["F_U1_2"] and "U1" not in r["moved"]
    assert it["finger"].bbox()[0] == fb[0] - 150
    NG.apply(s, s.current_cell_name, {"F_U1_2": (150.0, 0.0)})
    assert it["finger"].bbox() == fb


def test_finger_slide_keeps_the_bond_rules():
    from hlayout.scripting import hybridroute as H
    from hlayout.scripting import nudge as NG
    s = _fanned_die()
    d, _m = H.export_design(s, layers=2, keep_existing=True)
    feats = NG.features(d)
    P = NG.SR.ShapeProblem(d)
    f = next(x for x in feats if x.get("pid") == "F_U1_7")
    for ux, uy in ((0.0, 1.0), (0.0, -1.0)):
        sl = NG.finger_slide(d, feats, "F_U1_7", 300.0, ux, uy, {}, P, P.min_space)
        assert sl is not None
        assert sl[0] * ux + sl[1] * uy >= 300 - 1e-6
        die = d["dies"][0]
        w = next(w for w in d["wires"] if w["to"]["pad"] == "F_U1_7")
        pad = next(q for q in die["pads"] if q["id"] == w["from"]["pad"])
        px = die["origin"]["x"] + pad["position"]["x"]
        py = die["origin"]["y"] + pad["position"]["y"]
        cx = (f["rect"][0] + f["rect"][2]) / 2 + sl[0]
        cy = (f["rect"][1] + f["rect"][3]) / 2 + sl[1]
        bw = d["rules"]["bondWire"]
        ln = math.hypot(cx - px, cy - py)
        assert bw["minLengthUm"] - 1 <= ln <= bw["maxLengthUm"] + 1
        # pad 7 is on the right side: the bond leaves within the angle of +x
        ang = math.degrees(math.atan2(abs(cy - py), cx - px))
        assert ang <= bw["maxAngleDeg"] + 0.5
    # asked to move further than any legal spot allows: no slide
    assert NG.finger_slide(d, feats, "F_U1_7", 50000.0, 0.0, 1.0, {}, P, P.min_space) is None


def test_plan_slides_a_finger_before_moving_its_die(monkeypatch):
    """A finger in the way is slid on its own; the die doesn't move."""
    from hlayout.scripting import hybridroute as H
    from hlayout.scripting import nudge as NG
    s = _fanned_die()
    d, _m = H.export_design(s, layers=2, keep_existing=True)
    feats = NG.features(d)
    fi = next(i for i, x in enumerate(feats) if x.get("pid") == "F_U1_7")
    r = feats[fi]["rect"]
    fake = {"path": [((r[0] + r[2]) / 2, r[1] - 100)], "feats": feats,
            "P": NG.SR.ShapeProblem(d), "hits": {fi: (250.0, (0.0, 1.0), ((r[0] + r[2]) / 2, r[1] - 100))}}
    monkeypatch.setattr(NG, "blockers", lambda *a, **k: fake)
    monkeypatch.setattr(NG, "bottleneck", lambda *a, **k: None)
    pl = NG.plan(d, [{"net": "NX", "from": "A", "to": "B"}])
    assert "F_U1_7" in pl["moves"] and "U1" not in pl["moves"]
    assert pl["moves"]["F_U1_7"][1] >= 250
    # the die locked: its fingers stay too
    pl2 = NG.plan(d, [{"net": "NX", "from": "A", "to": "B"}], locked={"U1"})
    assert not pl2["moves"]

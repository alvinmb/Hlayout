# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Planar router (one conductor, negotiated, wire-bond jumpers) and Place and
Route (parts moved with the routing live). The results are checked with
shapely, not with the router's own maps."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

pytest.importorskip("shapely")
pytest.importorskip("scipy")

from shapely.geometry import LineString, box
from shapely.ops import unary_union

from hlayout.core.errors import LayoutError
from hlayout.io.techfile import (load_bond_rules, load_resistor_geometry_rules, load_route_rules,
                                 save_bond_rules, save_resistor_geometry_rules, save_route_rules)
from hlayout.scripting import Session
from hlayout.scripting import hybridroute as H
from hlayout.scripting import place_route as Q
from hlayout.scripting import planar_kernel as KN
from hlayout.scripting import planar_router as PR
from hlayout.scripting import shape_router as SR

ENGINES = [False] + ([True] if KN.AVAILABLE else [])


def _design(pads, w=12000, h=8000, comps=(), dies=(), wires=(), jmax=2500):
    return {"schemaVersion": 1, "name": "T",
            "substrate": {"widthUm": w, "heightUm": h},
            "stack": {"layers": [{"name": "COND1", "kind": "CONDUCTOR"}]},
            "dies": list(dies), "components": list(comps), "wires": list(wires),
            "substratePads": [{"id": i, "net": n, "layer": "COND1", "position": {"x": x, "y": y},
                               "widthUm": pw, "heightUm": ph, "role": "EXTERNAL"}
                              for i, n, x, y, pw, ph in pads],
            "routing": {"routingLayers": ["COND1"], "jumpersAllowed": True, "orthogonal": True},
            "rules": {"conductor": {"minLineUm": 300, "minSpaceUm": 300, "edgeClearanceUm": 250},
                      "jumper": {"minLengthUm": 1000, "maxLengthUm": jmax},
                      "pads": {"jumperLandUm": 300}}}


CROSS = [("P1", "A", 600, 600, 600, 600), ("P2", "A", 11400, 7400, 600, 600),
         ("P3", "B", 600, 7400, 600, 600), ("P4", "B", 11400, 600, 600, 600)]


def _copper(res):
    """net -> its 1st-conductor copper as drawn (square track ends)."""
    out = {}
    for p in res["design"]["substratePads"]:
        out.setdefault(p["net"], []).append(box(*SR._rect_of_pad(p)))
    for c in res["design"]["components"]:
        for k in ("pinA", "pinB"):
            if c.get(k):
                out.setdefault(c[k]["net"], []).append(box(*SR._comp_pin_rect(c, c[k])))
    for t in res["traces"]:
        ln = LineString([(q["x"], q["y"]) for q in t["points"]])
        out.setdefault(t["net"], []).append(ln.buffer(t["widthUm"] / 2.0, cap_style=3, join_style=2))
    return {n: unary_union(g) for n, g in out.items()}


def _bonds(res):
    pos = {p["id"]: (p["position"]["x"], p["position"]["y"]) for p in res["design"]["substratePads"]}
    return [LineString([pos[w["from"]["pad"]], pos[w["to"]["pad"]]])
            for w in res["design"]["wires"] if w["id"].startswith("JW_")]


def _check(res, space=300.0):
    cu = _copper(res)
    nets = sorted(cu)
    for i, a in enumerate(nets):
        for b in nets[i + 1:]:
            assert cu[a].distance(cu[b]) >= space - 1.0, (a, b)
    bodies = [box(*SR._comp_body_rect(c)) for c in res["design"]["components"]
              if "COND1" in (c.get("obstacleLayers") or [])]
    routed = unary_union([LineString([(q["x"], q["y"]) for q in t["points"]]).buffer(
        t["widthUm"] / 2.0, cap_style=3, join_style=2) for t in res["traces"]] or [box(0, 0, 0, 0)])
    # inside its own pad a track adds no copper
    pads = unary_union([box(*SR._comp_pin_rect(c, c[k])) for c in res["design"]["components"]
                        for k in ("pinA", "pinB") if c.get(k)] or [box(0, 0, 0, 0)])
    outside = routed.difference(pads.buffer(0.5))
    for b in bodies:
        assert outside.distance(b) >= space - 1.0
    sub = res["design"]["substrate"]
    if res["traces"]:
        x0, y0, x1, y1 = routed.bounds
        assert min(x0, y0, sub["widthUm"] - x1, sub["heightUm"] - y1) >= 249.0
    js = _bonds(res)
    dies = [box(*SR._die_rect(d)) for d in res["design"]["dies"]]
    for p in res["design"]["substratePads"]:
        if p["role"] == "JUMPER_LAND":
            assert all(box(*SR._rect_of_pad(p)).distance(x) >= space - 1.0 for x in dies)
    lo, hi = (res["design"]["rules"]["jumper"][k] for k in ("minLengthUm", "maxLengthUm"))
    for i, j in enumerate(js):
        assert lo - 1 <= j.length <= hi + 1
        assert not any(j.intersects(b.buffer(-1)) for b in bodies)
        assert all(j.distance(k) >= space - 1.0 for k in js[i + 1:])


def _joined(res, net):
    """Every pad of ``net`` on one piece of copper (jumpers count)."""
    parts = [LineString([(q["x"], q["y"]) for q in t["points"]]).buffer(t["widthUm"] / 2.0)
             for t in res["traces"] if t["net"] == net]
    parts += [box(*SR._rect_of_pad(p)) for p in res["design"]["substratePads"] if p["net"] == net]
    pos = {p["id"]: p["position"] for p in res["design"]["substratePads"]}
    parts += [LineString([(pos[w[e]["pad"]]["x"], pos[w[e]["pad"]]["y"]) for e in ("from", "to")]).buffer(5)
              for w in res["design"]["wires"] if w["id"].startswith("JW_") and w["net"] == net]
    return unary_union(parts).geom_type == "Polygon"


@pytest.mark.parametrize("compiled", ENGINES)
def test_a_crossing_becomes_one_jumper(compiled, monkeypatch):
    monkeypatch.setattr(KN, "AVAILABLE", compiled)
    # the pads sit in the corners, the edge clearance leaves no way round
    res = PR.route(_design(CROSS))
    assert res["stats"]["routed"] == res["stats"]["connections"] == 2
    assert res["stats"]["jumpersAdded"] == 1 and not res["crossovers"]
    _check(res)
    assert _joined(res, "A") and _joined(res, "B")


@pytest.mark.parametrize("compiled", ENGINES)
def test_a_way_round_beats_a_jumper(compiled, monkeypatch):
    monkeypatch.setattr(KN, "AVAILABLE", compiled)
    pads = [("P1", "A", 2000, 4000, 600, 600), ("P2", "A", 9000, 4000, 600, 600),
            ("P3", "B", 5500, 3200, 600, 600), ("P4", "B", 5500, 4800, 600, 600)]
    res = PR.route(_design(pads))
    assert res["stats"]["routed"] == 2 and res["stats"]["jumpersAdded"] == 0
    _check(res)


def test_jumpers_off_leaves_the_crossing_open_not_shorted():
    res = PR.route(_design(CROSS), jumpers=False)
    assert res["stats"]["routed"] == 1 and len(res["unrouted"]) == 1
    _check(res)


@pytest.mark.parametrize("compiled", ENGINES)
def test_a_jumper_never_lands_on_a_die_or_a_header_pad(compiled, monkeypatch):
    monkeypatch.setattr(KN, "AVAILABLE", compiled)
    # Q1's attach pad (net A) shows a 100 um rim round the die; net B walls
    # it off from the header pad IO1, so A must jump
    die = {"refdes": "Q1", "origin": {"x": 2700, "y": 3700}, "rotation": "R0",
           "widthUm": 600, "heightUm": 600, "attachKeepoutUm": 0, "pads": []}
    pads = [("Q1_3", "A", 3000, 4000, 800, 800), ("IO1", "A", 7000, 4000, 600, 600),
            ("P3", "B", 5000, 550, 600, 600), ("P4", "B", 5000, 7450, 600, 600)]
    res = PR.route(_design(pads, dies=[die]))
    assert res["stats"]["routed"] == 2 and res["stats"]["jumpersAdded"] == 1
    _check(res)
    io = box(6700, 3700, 7300, 4300)
    assert not any(box(*SR._rect_of_pad(p)).buffer(-1).intersects(io)
                   for p in res["design"]["substratePads"] if p["role"] == "JUMPER_LAND")


@pytest.mark.parametrize("compiled", ENGINES)
def test_jumpers_in_a_row_do_not_share_a_land(compiled, monkeypatch):
    monkeypatch.setattr(KN, "AVAILABLE", compiled)
    # two walls 1.2 mm apart: room for one land between them, not for two
    # jumpers side by side -- and a third net far enough off to be hopped fairly
    pads = [("P1", "A", 1500, 4000, 600, 600), ("P2", "A", 10500, 4000, 600, 600)]
    for k, (n, x) in enumerate((("B", 4000), ("C", 5200), ("D", 8000))):
        pads += [(f"W{k}", n, x, 550, 300, 600), (f"V{k}", n, x, 7450, 300, 600)]
    res = PR.route(_design(pads))
    assert res["stats"]["routed"] == 4, res["unrouted"]
    _check(res)


def test_max_jumpers_is_kept():
    pads = CROSS + [("P5", "C", 600, 4000, 600, 600), ("P6", "C", 11400, 4000, 600, 600)]
    free = PR.route(_design(pads))
    assert free["stats"]["jumpersAdded"] >= 2
    res = PR.route(_design(pads), max_jumpers=1)
    assert res["stats"]["jumpersAdded"] <= 1
    assert res["stats"]["routed"] + len(res["unrouted"]) == res["stats"]["connections"]
    _check(res)


def test_a_track_meets_its_pad_on_the_centre_line():
    pads = [("P1", "A", 2030, 2030, 400, 400), ("P2", "A", 9070, 6010, 400, 400)]
    res = PR.route(_design(pads))
    ends = [t["points"][k] for t in res["traces"] for k in (0, -1)]
    legs = [(t["points"][0], t["points"][1]) for t in res["traces"]] + \
           [(t["points"][-1], t["points"][-2]) for t in res["traces"]]
    for (x, y) in ((2030, 2030), (9070, 6010)):
        a, b = next((a, b) for a, b in legs if abs(a["x"] - x) <= 200 and abs(a["y"] - y) <= 200)
        assert (a["x"] == b["x"] == x) or (a["y"] == b["y"] == y)
    assert ends


def _resistor(ref, x, y, na, nb):
    pin = lambda n, dx: {"net": n, "position": {"x": dx, "y": 0}, "widthUm": 800, "heightUm": 1000,
                         "layer": "COND1"}
    return {"refdes": ref, "kind": "PRINTED_RESISTOR", "centre": {"x": x, "y": y}, "rotation": "R0",
            "bodyLengthUm": 1600, "bodyWidthUm": 1000, "keepoutUm": 0, "obstacleLayers": ["COND1"],
            "pinA": pin(na, -1000), "pinB": pin(nb, 1000)}


def _two_backwards():
    """Two resistors each the wrong way round between their pads: turning
    them takes out every crossing."""
    pads = [("P1", "A", 600, 2500, 600, 600), ("P2", "B", 11400, 2500, 600, 600),
            ("P3", "C", 600, 5500, 600, 600), ("P4", "D", 11400, 5500, 600, 600)]
    return _design(pads, comps=[_resistor("R1", 6000, 2500, "B", "A"),
                                _resistor("R2", 6000, 5500, "D", "C")])


def _board(d, **kw):
    a = dict(design=d, nofly=[], poses={"R1": (6000, 2500, 0), "R2": (6000, 5500, 0)},
             movable={"R1", "R2"}, region=(300, 300, 11700, 7700), cell=100.0, step=100.0)
    a.update(kw)
    return Q.Board(**a)


def test_moving_a_part_and_undoing_it_leaves_no_trace():
    import random
    b = _board(_two_backwards())
    b.route_all()
    R = b.R
    before = [m.copy() for m in (R.hard, R.pads, R.occ, R.fly, R.air)]
    pose, cost = b.poses(), b.cost()

    class Never(random.Random):
        def random(self):
            return 0.999999
    # far out of the way: longer, so refused at T ~ 0
    assert b.try_move({"R1": (6000, 3700, 0)}, 0.0, 1e-9, Never()) is None
    assert b.poses() == pose and b.cost() == cost
    for m, n in zip(before, (R.hard, R.pads, R.occ, R.fly, R.air)):
        assert (m == n).all()


def test_annealing_turns_the_resistors_round():
    b = _board(_two_backwards())
    c0 = b.route_all()
    r = b.anneal(4.0, seed=1)
    assert r["cost"] < c0 and not b.ill
    assert b.R.open_count() == 0 and b.R.jumper_count() == 0
    b.R.settle()
    res = b.R.result()
    # the moved parts are what must be checked against, not the design's
    x = {o: b.bodies[o].pose() for o in b.bodies}
    for c in res["design"]["components"]:
        px, py, rot = x[c["refdes"]]
        assert rot in (0, 90, 180, 270)
        c["centre"] = {"x": px, "y": py}
        for k in ("pinA", "pinB"):
            v = Q.rot_pt(c[k]["position"]["x"], c[k]["position"]["y"], rot)
            c[k]["position"] = {"x": v[0], "y": v[1]}
            if rot in (90, 270):
                c[k]["widthUm"], c[k]["heightUm"] = c[k]["heightUm"], c[k]["widthUm"]
        if rot in (90, 270):
            c["bodyLengthUm"], c["bodyWidthUm"] = c["bodyWidthUm"], c["bodyLengthUm"]
    _check(res)


def test_parts_keep_their_distance():
    b = _board(_two_backwards())
    assert not b.ill and b.fits({"R1": (6000, 2600, 0)})
    assert not b.fits({"R1": (6000, 5000, 0)})          # on top of R2
    assert not b.fits({"R1": (6000, 4300, 0)})          # 200 um from it
    assert b.fits({"R1": (6000, 4200, 0)})              # 300
    assert not b.fits({"R1": (400, 6800, 0)})           # over the edge


def test_a_coarse_route_carries_over_to_the_fine_grid():
    d = _design(CROSS)
    a, b = PR.Router(d, cell=200.0), PR.Router(d, cell=100.0)
    a.negotiate()
    b.adopt(a)
    assert b.jumper_count() == a.jumper_count() == 1
    assert abs(b.length() - a.length()) < 1.0
    assert not any(b.stale(k) or any(len(v) for v in b.clash(k)) for k in b.routes)
    b.complete()
    assert b.open_count() == 0
    _check(b.result())


def _session():
    """12 x 8 mm: four I/O pads and two printed resistors, drawn backwards."""
    s = Session.new("PR")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    g = load_resistor_geometry_rules(s.library)
    g["conductor_layer"] = 3
    save_resistor_geometry_rules(s.library, g)
    br = load_bond_rules(s.library)
    br.update(layer=59, die_pad_layers=[58])
    save_bond_rules(s.library, br)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 8000)
    for pin, (x, y) in {"1": (550, 2000), "2": (11450, 2000), "3": (550, 6000),
                        "4": (11450, 6000)}.items():
        s.rect(3, x - 300, y - 300, x + 300, y + 300, pin=pin)
    s.generate_resistor(6000, 2000, 600, 1200, ref_des="R1", ink_rsh=1000)
    s.generate_resistor(6000, 6000, 600, 1200, ref_des="R2", ink_rsh=1000)
    s.set_net_names({"IO.1": "A", "IO.2": "B", "IO.3": "C", "IO.4": "D",
                     "R1.1": "B", "R1.2": "A", "R2.1": "D", "R2.2": "C"})
    return s


def test_session_place_and_route_draws_a_clean_board():
    s = _session()
    r = s.place_and_route(minutes=0.05, seed=1)
    assert r["engine"] == "planar" and not r["unrouted"] and r["stats"]["connections"] == 4
    assert not r["place"]["illegal"] and r["traces"] and not r["refused_jumpers"]
    assert s.find_shorts() == []
    # nothing left to route in the cell as drawn
    assert not [n for n in s.sli(unrouted_only=True)["nets"] if n["segments"]]


def test_locked_parts_stay():
    s = _session()
    at = {r.label: (r.origin, r.rotation) for r in s.library.get_cell("TOP").srefs if r.label}
    s.lock_parts(["R1"])
    s.place_and_route(minutes=0.05, seed=1)
    now = {r.label: (r.origin, r.rotation) for r in s.library.get_cell("TOP").srefs if r.label}
    assert tuple(now["R1"][0]) == tuple(at["R1"][0]) and now["R1"][1] == at["R1"][1]


def test_settings_are_checked():
    s = _session()
    with pytest.raises(LayoutError):
        s.place_and_route(minuets=1)
    with pytest.raises(LayoutError):
        s.place_and_route(fresh=True)


def test_planar_engine_in_hybrid_route():
    s = _session()
    r = s.hybrid_route(layers=1, engine="planar", remove_existing=True)
    assert r["engine"] == "planar" and not r["unrouted"] and s.find_shorts() == []


def _crossing_session():
    """Two nets that must cross: pads in the corners of 12 x 8 mm."""
    s = _session()
    c = s.library.get_cell("TOP")
    c.shapes[:] = [sh for sh in c.shapes if not getattr(sh, "pin", "")]
    c.srefs[:] = []
    for pin, (x, y) in {"1": (550, 550), "2": (11450, 7450), "3": (550, 7450),
                        "4": (11450, 550)}.items():
        s.rect(3, x - 300, y - 300, x + 300, y + 300, pin=pin)
    s.set_net_names({"IO.1": "A", "IO.2": "A", "IO.3": "B", "IO.4": "B"}, replace=True)
    return s


def test_auto_takes_planar_and_leaves_shape_its_own_options():
    kw = dict(layers=1, engine="auto", remove_existing=True)
    st = _crossing_session().hybrid_route(**kw)
    assert st["engine"] == "planar" and st["jumpers"] == 1 and not st["unrouted"]
    for own in ({"jumper_chain": 2}, {"net_order": ["B"]}, {"crossings": "printed"}):
        assert _crossing_session().hybrid_route(time_budget=5, **own, **kw)["engine"] == "shape"


def test_auto_joins_on_to_the_tracks_it_keeps():
    s = _crossing_session()
    s.hybrid_route(layers=1, engine="auto", remove_existing=True)
    c = s.library.get_cell("TOP")
    n = len(c.shapes)
    st = s.hybrid_route(layers=1, engine="auto", remove_existing=False)
    assert not st["unrouted"] and st["traces"] == 0 and len(c.shapes) == n
    assert s.find_shorts() == []


def test_the_command_knows_the_engine():
    from hlayout.gui.commands import CommandInterpreter
    out = CommandInterpreter(_crossing_session(), None).run("HYBRID ROUTE layers=1 engine=planar keep=0")
    assert "[planar]" in out and "2/2 connections" in out


def test_a_track_runs_on_to_the_pad_centre():
    # a wide pad entered off its centre line, 50 um off the grid
    pads = [("P1", "A", 3050, 6050, 1600, 500), ("P2", "A", 3400, 1500, 400, 400)]
    res = PR.route(_design(pads))
    ends = [t["points"][k] for t in res["traces"] for k in (0, -1)]
    assert any(abs(e["y"] - 6050) <= 1 and 2250 <= e["x"] <= 3850 for e in ends)
    _check(res)


@pytest.mark.parametrize("compiled", ENGINES)
@pytest.mark.parametrize("off", [0, 33, 50, 67])
def test_fingers_a_track_and_a_space_apart_can_all_be_reached(compiled, off, monkeypatch):
    # 300 um fingers on 600 um pitch: only each one's own centre line keeps
    # the spacing, wherever the grid falls
    monkeypatch.setattr(KN, "AVAILABLE", compiled)
    pads = []
    for i, n in enumerate("ABCDE"):
        x = 4000 + off + 600 * i
        pads += [("F" + n, n, x, 2000 + off, 300, 300), ("T" + n, n, 2000 + 2000 * i, 7000, 600, 600)]
    res = PR.route(_design(pads))
    assert res["stats"]["routed"] == 5 and not res["issues"], res["unrouted"]
    _check(res)


@pytest.mark.parametrize("seed", range(6))
def test_random_boards_keep_every_rule(seed):
    import random
    rng = random.Random(seed)
    pads, taken = [], []
    for i in range(22):
        for _t in range(200):
            w, h = rng.choice(((300, 300), (400, 250), (250, 400), (800, 600)))
            x, y = rng.randint(700, 11300), rng.randint(700, 7300)
            b = box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)
            if all(b.distance(q) >= 300 for q in taken):
                taken.append(b)
                pads.append((f"P{i}", "ABCDEFGH"[i % 8], x, y, w, h))
                break
    res = PR.route(_design(pads))
    assert not res["issues"]
    _check(res)


def test_a_missing_or_broken_numba_falls_back_to_scipy():
    import subprocess
    code = ("import sys, importlib.abc\n"
            "class F(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'numba': raise OSError('DLL load failed')\n"
            "sys.meta_path.insert(0, F())\n"
            "from hlayout.scripting import planar_kernel as K, planar_router as PR\n"
            f"r = PR.route({_design(CROSS)!r})\n"
            "assert not K.AVAILABLE and r['stats']['routed'] == 2\n")
    root = os.path.join(os.path.dirname(__file__), "..")
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_the_installer_builds_include_numba():
    root = os.path.join(os.path.dirname(__file__), "..")
    read = lambda *p: open(os.path.join(root, *p), encoding="utf-8-sig").read()
    assert "\nnumba" in read("packaging", "requirements.txt")
    for p in (("packaging", "windows", "build.ps1"), ("packaging", "linux", "build.sh"),
              (".github", "workflows", "build-installers.yml")):
        t = read(*p).replace("\\", "/")
        assert "-r packaging/requirements.txt" in t and "-r requirements.txt" not in t, p


def test_a_track_may_run_under_a_die_bond():
    # net B's only way between the walls is under Q1's bond (die to finger FA)
    die = {"refdes": "Q1", "origin": {"x": 1700, "y": 3700}, "rotation": "R0", "widthUm": 600,
           "heightUm": 600, "attachKeepoutUm": 0,
           "pads": [{"id": "1", "net": "A", "position": {"x": 500, "y": 300}, "widthUm": 100,
                     "heightUm": 100}]}
    wire = {"id": "W1", "net": "A", "from": {"kind": "DIE_PAD", "die": "Q1", "pad": "1"},
            "to": {"kind": "SUBSTRATE_PAD", "pad": "F_Q1_1"}}
    pads = [("F_Q1_1", "A", 4200, 4000, 400, 400), ("P2", "A", 9000, 4000, 600, 600),
            ("P3", "B", 3200, 600, 600, 600), ("P4", "B", 3200, 7400, 600, 600)]
    res = PR.route(_design(pads, dies=[die], wires=[wire]))
    assert res["stats"]["routed"] == 2 and res["stats"]["jumpersAdded"] == 0
    bond = LineString([(2200, 4000), (4200, 4000)])
    b = [LineString([(q["x"], q["y"]) for q in t["points"]]) for t in res["traces"] if t["net"] == "B"]
    assert any(t.crosses(bond) for t in b)
    _check(res)


def test_the_audit_lists_tracks_under_die_bonds_only_when_asked():
    path = os.path.join(os.path.dirname(__file__), "..", "LAYOUT_EXAMPLES", "example_pre_amp",
                        "PRE+AMP.gds")
    if not os.path.exists(path):
        pytest.skip("no PRE+AMP example")
    s = Session.open_design(path)
    c = s.library.get_cell(s.current_cell_name)
    s.unroute()
    kinds = lambda **k: [f["kind"] for f in s.audit_routing(**k)]
    before = kinds(bond_over_copper=True).count("DIE BOND OVER COPPER")
    # a track straight across the middle of one of the dies' bonds
    bond = next(sh for sh in c.shapes if sh.layer == 59 and len(getattr(sh, "points", ())) == 2)
    (x0, y0), (x1, y1) = bond.points
    mx, my, L = (x0 + x1) / 2, (y0 + y1) / 2, max(1.0, ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5)
    ux, uy = -(y1 - y0) / L, (x1 - x0) / L
    s.path(3, [(round(mx - 400 * ux), round(my - 400 * uy)),
               (round(mx + 400 * ux), round(my + 400 * uy))], 100)
    assert "DIE BOND OVER COPPER" not in kinds()
    assert kinds(bond_over_copper=True).count("DIE BOND OVER COPPER") > before


def test_the_audit_knows_a_die_inside_a_wrapper_cell():
    # op_amp's 2N2219 parts hold a 2N3906 die cell, the bond pads one deeper
    path = os.path.join(os.path.dirname(__file__), "..", "LAYOUT_EXAMPLES", "example_op_amp_C&W",
                        "op_amp_C&W.gds")
    if not os.path.exists(path):
        pytest.skip("no op_amp example")
    s = Session.open_design(path)
    found = s.audit_routing()
    assert not [f for f in found if f["kind"] == "BOND OVER PART"]
    assert any(f["message"].startswith("die bond from Q1 ") for f in found)
    # a wire that really crosses a die is still caught
    q = next(r for r in s.library.get_cell(s.current_cell_name).srefs if r.label == "Q1")
    x, y = map(int, q.origin)
    s.path(59, [(x - 900, y + 60), (x + 900, y + 60)], 30)
    assert any(f["kind"] == "BOND OVER PART" and f["message"].endswith("over Q1")
               for f in s.audit_routing())

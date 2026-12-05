# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interactive route (IROUTE), Phase 1: pick one SLI, route it, lock it."""
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest.importorskip("shapely")
pytest.importorskip("scipy")

from hlayout.core.errors import LayoutError
from hlayout.scripting import Session
from hlayout.scripting import hybridroute as H
from hlayout.scripting import iroute as IR
from hlayout.scripting.shape_router import Terminal, _only_groups

ROOT = os.path.join(os.path.dirname(__file__), "..")
PREAMP = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_pre_amp", "PRE+AMP.gds")


@pytest.fixture
def board(tmp_path):
    if not os.path.isfile(PREAMP):
        pytest.skip("PRE+AMP example not present")
    dst = tmp_path / "PRE+AMP.gds"
    shutil.copy(PREAMP, dst)
    if os.path.isfile(PREAMP + ".hlaux"):
        shutil.copy(PREAMP + ".hlaux", str(dst) + ".hlaux")
    s = Session.open_design(str(dst))
    s.unroute()
    return s


def _count(s):
    return len(s.library.get_cell(s.current_cell_name).shapes)


def test_only_groups_keeps_the_two_groups_nearest_the_ends():
    t = lambda i, x: Terminal(f"t{i}", "N", "COND1", (x, 0, x + 10, 10))
    groups = {"N": [[t(0, 0)], [t(1, 100)], [t(2, 200)]], "M": [[t(3, 0)], [t(4, 50)]]}
    out = _only_groups(groups, {"net": "N", "a": [205, 5], "b": [3, 5]})
    assert list(out) == ["N"]
    assert {g[0].tid for g in out["N"]} == {"t0", "t2"}
    assert _only_groups(groups, {"net": "N", "a": [0, 0], "b": [5, 5]}) == {}


def test_mode_names():
    assert IR.norm_mode("2L") == "2layer"
    assert IR.norm_mode("XOVER") == "xover"
    with pytest.raises(LayoutError):
        IR.norm_mode("diagonal")


def test_plan_routes_one_sli_and_changes_nothing(board):
    n0, sl0 = _count(board), board.iroute_slis()
    x = sl0[0]
    p = board.iroute_plan(sli=(*x["a"], *x["b"]))
    assert p["ok"], p["reason"]
    assert p["net"] == x["net"]
    assert p["preview"] and p["summary"]["length_um"] > 0
    assert _count(board) == n0
    assert len(board.iroute_slis()) == len(sl0)


def test_commit_draws_one_connection_and_locks_it(board):
    sl0 = board.iroute_slis()
    p = board.iroute(sli=(*sl0[0]["a"], *sl0[0]["b"]))
    assert p["drawn"] and p["drawn"]["locked"] > 0
    assert len(board.iroute_slis()) == len(sl0) - 1
    assert board.iroute_locked() == p["drawn"]["locked"]
    assert board.find_shorts() == []


def test_pick_by_point_takes_the_nearest_sli(board):
    x = board.iroute_slis()[3]
    mid = ((x["a"][0] + x["b"][0]) / 2, (x["a"][1] + x["b"][1]) / 2)
    p = board.iroute_plan(at=mid)
    assert p["net"] == x["net"]


def test_unroute_and_autoroute_leave_locked_routes_alone(board):
    sl0 = board.iroute_slis()
    p = board.iroute(sli=(*sl0[0]["a"], *sl0[0]["b"]))
    locked = board.iroute_locked()
    u = board.unroute(keep_locked=True)            # what Autoroute's own passes do
    assert u["locked_kept"] == locked
    assert board.iroute_locked() == locked
    assert len(board.iroute_slis()) == len(sl0) - 1
    # a full Autoroute that removes the old routing still sees them as fixed
    design, mapping = H.export_design(board, layers=1, keep_existing=False)
    assert mapping["locked"] == locked
    assert any(ft["net"] == p["net"] for ft in design["routing"]["fixedTraces"])
    assert board.iroute_release() == locked
    assert board.iroute_locked() == 0
    board.unroute()
    assert len(board.iroute_slis()) == len(sl0)


def test_undo_takes_the_whole_route_out(board):
    n0 = _count(board)
    sl0 = board.iroute_slis()
    board.iroute(sli=(*sl0[0]["a"], *sl0[0]["b"]))
    assert _count(board) > n0
    board.undo()
    assert _count(board) == n0
    assert board.iroute_locked() == 0


def test_jumper_mode_uses_no_crossovers(board):
    sl0 = board.iroute_slis()
    p = board.iroute_plan(sli=(*sl0[0]["a"], *sl0[0]["b"]), mode="jumper")
    assert p["engine"] == "shape"
    assert p["summary"]["crossovers"] == 0


def test_no_sli_left_is_an_error(board):
    with pytest.raises(LayoutError):
        board.iroute_plan(net="NO_SUCH_NET_XYZ")


OPAMP = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_op_amp_C&W", "op_amp_C&W.gds")


@pytest.fixture
def opamp(tmp_path):
    if not os.path.isfile(OPAMP):
        pytest.skip("op_amp example not present")
    dst = tmp_path / "op_amp.gds"
    shutil.copy(OPAMP, dst)
    if os.path.isfile(OPAMP + ".hlaux"):
        shutil.copy(OPAMP + ".hlaux", str(dst) + ".hlaux")
    s = Session.open_design(str(dst))
    s.unroute()
    # the example board as it is: a short already in it (one of Q8's bonds
    # lands on Q18's attach pad -- visible since nets are named through
    # wire bonds) is not the router's; only new ones count
    s._shorts_before = {frozenset(x["nets"]) for x in s.find_shorts()}
    return s


def _new_shorts(s):
    return [x for x in s.find_shorts()
            if frozenset(x["nets"]) not in getattr(s, "_shorts_before", set())]


def test_no_connect_nets_are_not_slis(opamp):
    assert not [x for x in opamp.iroute_slis() if x["net"].lower().startswith("unconnected")]


def test_an_sli_to_a_header_pin_is_a_header_bond_not_a_track(opamp):
    lay = opamp._boundary_layer()
    sb = opamp._boundary_bbox(opamp.library.get_cell(opamp.current_cell_name), lay)
    off = [x for x in opamp.iroute_slis()
           if any(not (sb[0] <= e[0] <= sb[2] and sb[1] <= e[1] <= sb[3]) for e in (x["a"], x["b"]))]
    if not off:
        pytest.skip("no header SLI on this board")
    p = opamp.iroute_plan(sli=(*off[0]["a"], *off[0]["b"]))
    assert not p["ok"] and "header" in p["reason"]


def test_crossover_strip_follows_the_router_settings(board):
    # route until a crossover is needed, then check its strip
    st = H.load_settings(board.library)
    st.update(xo_diel_side=200.0, xo_diel_gap=400.0, xo_contact=500.0)
    H.save_settings(board.library, st)
    for _ in range(80):
        sl = board.iroute_slis()
        if not sl:
            break
        for x in sl:
            p = board.iroute_plan(sli=(*x["a"], *x["b"]), mode="xover", collide="walk")
            if p["ok"]:
                break
        else:
            break
        xs = [q for q in p["preview"] if q["kind"] == "crossover"]
        if xs:
            c = [x for x in p["routed"]["crossovers"]][0]
            assert c["widthUm"] + 2 * 200 == c["dielWidthUm"]
            assert int(c.get("dielGapUm") or 0) == 400
            assert int(c.get("landUm") or 0) == 500
            return
        board.iroute_commit(p)
    pytest.skip("no crossover was needed")


def test_auto_tries_a_crossover_before_a_jumper(board, monkeypatch):
    seen = []
    real = IR._run_engine

    def spy(session, design, mapping, mode, *a, **k):
        seen.append(mode)
        return real(session, design, mapping, mode, *a, **k)
    monkeypatch.setattr(IR, "_run_engine", spy)
    sl = board.iroute_slis()
    board.iroute_plan(sli=(*sl[0]["a"], *sl[0]["b"]))
    assert seen[0] in ("xover", "2layer")
    assert "jumper" not in seen[:1]


def test_jumpers_keep_to_the_wire_bond_rules(opamp):
    # route the board in auto until a jumper is the only way left
    from hlayout.io.techfile import load_bond_rules
    br = load_bond_rules(opamp.library)
    R = opamp._rules_with_drc(opamp.freerouting_rules())
    land = max(float(R.get("signal_width", 300)), float(R.get("bond_finger", 400) or 400))
    done = set()
    for _ in range(120):
        sl = [x for x in opamp.iroute_slis() if (x["net"], x["a"], x["b"]) not in done]
        if not sl:
            break
        x = sl[0]
        p = opamp.iroute_plan(sli=(*x["a"], *x["b"]), collide="walk")
        if not p["ok"]:
            done.add((x["net"], x["a"], x["b"]))
            continue
        js = [q for q in p["preview"] if q["kind"] == "jumper"]
        if js:
            assert p["tried"][-1] == "jumper" and "xover" in p["tried"]   # a crossover first
            for q in js:
                (x0, y0), (x1, y1) = q["points"]
                L = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
                assert br["min_length"] - 1 <= L <= br["max_length"] + 1
            assert all(q["width"] == round(land) for q in p["preview"] if q["kind"] == "land")
            return
        opamp.iroute_commit(p)
    pytest.skip("no jumper was needed")


def test_a_jumper_attempt_answers_within_seconds(opamp):
    import time
    t = time.time()
    for x in opamp.iroute_slis()[:5]:
        opamp.iroute_plan(sli=(*x["a"], *x["b"]), mode="jumper")
    assert time.time() - t < 5 * 2.5


def _state(s):
    cell = s.library.get_cell(s.current_cell_name)
    shapes = sorted((IR._sig(sh), type(sh).__name__) for sh in cell.shapes)
    parts = sorted((r.cell_name, tuple(r.origin), r.rotation, bool(r.x_reflection)) for r in cell.srefs)
    keys = {k: s.library.tech_params.get(k) for k in (IR.LOCK_KEY, IR.ROUTES_KEY)}
    return shapes, parts, keys


def test_shove_pushes_interactive_routes_aside(opamp):
    # route everything walking round; then shove where walking failed
    failed = []
    for _ in range(150):
        sl = [x for x in opamp.iroute_slis() if (x["net"], x["a"], x["b"]) not in failed]
        if not sl:
            break
        x = sl[0]
        p = opamp.iroute_plan(sli=(*x["a"], *x["b"]), collide="walk")
        if p["ok"]:
            opamp.iroute_commit(p)
        else:
            failed.append((x["net"], x["a"], x["b"]))
    for net, a, b in failed:
        before = _state(opamp)
        p = opamp.iroute_plan(sli=(*a, *b), collide="shove")
        assert _state(opamp) == before                 # planning changes nothing
        if not p["ok"] or not p["pushed"]:
            continue
        assert net not in p["pushed"]
        d = opamp.iroute_commit(p)
        assert d["removed"] > 0 and d["pushed"]
        after = _state(opamp)
        assert after[1] == before[1]                   # no part moved
        assert _new_shorts(opamp) == []
        opamp.undo()
        assert _state(opamp) == before                 # one undo puts it all back
        return
    pytest.skip("no blockage that shove could clear on this board")


def test_walk_mode_never_moves_anything(board):
    sl = board.iroute_slis()
    board.iroute(sli=(*sl[0]["a"], *sl[0]["b"]))
    p = board.iroute_plan(sli=(*sl[1]["a"], *sl[1]["b"]), collide="walk")
    assert p["pushed"] == [] and not p.get("steps")


def test_bad_collide_mode():
    with pytest.raises(LayoutError):
        IR.plan(None, collide="bulldoze")


def test_a_tight_mitred_corner_is_split_into_round_legs():
    from hlayout.core.library import Library
    from hlayout.core.shapes import Path as P_
    lib = Library("T")
    c = lib.new_cell("C")
    tr = c.add_path(3, [(0, 0), (1000, 0), (1000, 1000)], 300, cap="round")
    c.add_rectangle(3, 1200, -400, 1600, -200)         # 265 um off the mitred corner
    far = c.add_path(3, [(0, 3000), (1000, 3000), (1000, 4000)], 300, cap="round")
    n = H.split_tight_corners(c, [tr, far], 300.0, (3,))
    assert n == 1
    paths = [s for s in c.shapes if isinstance(s, P_)]
    assert [s.points for s in paths if s.points[0] == (0, 0) or s.points[0] == (1000, 0)] == \
        [[(0, 0), (1000, 0)], [(1000, 0), (1000, 1000)]]
    assert far in c.shapes                             # room to spare: untouched


def test_the_sandbox_puts_moved_parts_and_their_bonds_back(opamp):
    from hlayout.scripting import nudge as NG
    name = opamp.current_cell_name
    cell = opamp.library.get_cell(name)
    ref = next(r for r in cell.srefs if r.label and r.label.startswith("Q"))
    before = _state(opamp)
    with IR._sandbox(opamp, name):
        NG.apply(opamp, name, {ref.label: (200.0, 0.0)})
        assert _state(opamp) != before
    assert _state(opamp) == before
    assert any(r is ref for r in cell.srefs)              # the same objects, restored


def test_nudge_moves_parts_only_when_routes_cant_give_way(opamp):
    # walk the board; then, where walking fails, planning with nudge leaves
    # the design exactly as it was, and any part it moves is unlocked
    failed = []
    for _ in range(150):
        sl = [x for x in opamp.iroute_slis() if (x["net"], x["a"], x["b"]) not in failed]
        if not sl:
            break
        x = sl[0]
        p = opamp.iroute_plan(sli=(*x["a"], *x["b"]), collide="walk")
        if p["ok"]:
            opamp.iroute_commit(p)
        elif not p.get("joined") and not p.get("header"):
            failed.append((x["net"], x["a"], x["b"]))
        else:
            failed.append((x["net"], x["a"], x["b"]))
    locked = set(opamp.locked_parts())
    for net, a, b in failed[:6]:
        before = _state(opamp)
        p = opamp.iroute_plan(sli=(*a, *b), collide="nudge")
        assert _state(opamp) == before
        if p["ok"] and p.get("moved"):
            assert not set(p["moved"]) & locked
            d = opamp.iroute_commit(p)
            assert set(d["moved"]) == set(p["moved"])
            assert _new_shorts(opamp) == []
            opamp.undo()
            assert _state(opamp) == before
            return
    pytest.skip("no pick here needed a part moved")


def test_a_jumper_land_keeps_the_spacing_at_its_corners():
    from hlayout.scripting import shape_router as SR
    sp = SR.ShapeSpace(boundary=None, min_space=300.0)
    sp.add("COND1", "A", (1000.0, 1000.0, 2000.0, 2000.0))
    # a 400 um land centred diagonally off the copper's corner: the round
    # test passes (centre 509 um > 200 + 300), the square's corner is 226 um away
    x = y = 2000.0 + 360.0
    assert SR._point_clear(sp, x, y, 200.0 + 300.0, "B", sp.layer_blockers("COND1"))
    assert not SR._land_clear(sp, x, y, 200.0, "B", sp.layer_blockers("COND1"))


@pytest.fixture
def routed(tmp_path):
    """PRE+AMP as committed: routed by Autoroute."""
    if not os.path.isfile(PREAMP):
        pytest.skip("PRE+AMP example not present")
    dst = tmp_path / "PRE+AMP_routed.gds"
    shutil.copy(PREAMP, dst)
    if os.path.isfile(PREAMP + ".hlaux"):
        shutil.copy(PREAMP + ".hlaux", str(dst) + ".hlaux")
    return Session.open_design(str(dst))


def test_count_matches_the_sli_list(board):
    c = board.iroute_count()
    sl = board.iroute_slis()
    assert c["total"] == len(sl) == sum(c["by_net"].values())
    assert c["nets"] == len({x["net"] for x in sl})


def test_rip_up_an_interactive_route_brings_its_sli_back(board):
    n0 = board.iroute_count()["total"]
    x = board.iroute_slis()[5]
    p = board.iroute(sli=(*x["a"], *x["b"]))
    tr = [q for q in p["preview"] if q["kind"] == "track"][0]["points"]
    assert board.iroute_count()["total"] == n0 - 1
    r = board.iroute_ripup(((tr[0][0] + tr[1][0]) / 2, (tr[0][1] + tr[1][1]) / 2))
    assert r["kind"] == "route" and r["net"] == p["net"]
    assert board.iroute_count()["total"] == n0
    assert board.iroute_locked() == 0


def test_rip_up_one_autoroute_connection_at_a_time(routed):
    import random
    from hlayout.core.shapes import Path
    name = routed.current_cell_name
    la, lb = routed._route_layers()
    cell = lambda: routed.library.get_cell(name)
    tracks = [t for t in cell().shapes if isinstance(t, Path) and t.layer in (la, lb)
              and not getattr(t, "pin", "")]
    before = _state(routed)
    n0 = routed.iroute_count()["total"]
    for t in random.Random(5).sample(tracks, 10):
        mid = ((t.points[0][0] + t.points[1][0]) / 2, (t.points[0][1] + t.points[1][1]) / 2)
        r = routed.iroute_ripup(mid)
        assert r["kind"] == "track" and r["removed"] >= 1
        assert routed.iroute_count()["total"] == n0 + 1          # exactly one connection
        assert routed.find_shorts() == []
        routed.undo()
        assert _state(routed) == before


def test_rip_up_needs_a_track(board):
    with pytest.raises(LayoutError):
        board.iroute_ripup((-10 ** 7, -10 ** 7))


def test_unroute_all_deletes_interactive_routes_too(board):
    sl0 = board.iroute_slis()
    for x in sl0[:3]:
        board.iroute(sli=(*x["a"], *x["b"]))
    n_locked = board.iroute_locked()
    assert n_locked > 0
    u = board.unroute()
    assert u["interactive"] == n_locked and u["locked_kept"] == 0
    assert board.iroute_locked() == 0
    assert IR.live_routes(board, board.current_cell_name) == {}
    assert len(board.iroute_slis()) == len(sl0)
    board.undo()
    assert board.iroute_locked() == n_locked


# --- user-directed moves and part-way routes -------------------------------

def _walk_all(s, n=150):
    """Route the board one SLI at a time walking round; the picks that failed."""
    failed = []
    for _ in range(n):
        sl = [x for x in s.iroute_slis() if (x["net"], x["a"], x["b"]) not in failed]
        if not sl:
            break
        x = sl[0]
        p = s.iroute_plan(sli=(*x["a"], *x["b"]), collide="walk", partial=False)
        if p["ok"]:
            s.iroute_commit(p)
        else:
            failed.append((x["net"], x["a"], x["b"]))
    return failed


def test_move_and_fix_items_parse():
    assert IR._items(None, None, None) is None


def test_item_at_finds_a_part_and_a_route(board):
    name = board.current_cell_name
    cell = board.library.get_cell(name)
    from hlayout.scripting.hybridroute import _world_bbox
    ref = min((r for r in cell.srefs if r.label), key=lambda r: (
        (_world_bbox(board.library, r)[2] - _world_bbox(board.library, r)[0]) *
        (_world_bbox(board.library, r)[3] - _world_bbox(board.library, r)[1])))
    bb = _world_bbox(board.library, ref)
    it = IR.item_at(board, ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2))
    assert it[0] == "part"
    x = board.iroute_slis()[0]
    p = board.iroute_plan(sli=(*x["a"], *x["b"]))
    board.iroute_commit(p)
    tr = [q for q in p["preview"] if q["kind"] == "track"][0]["points"]
    it = IR.item_at(board, ((tr[0][0] + tr[1][0]) / 2, (tr[0][1] + tr[1][1]) / 2), tol=20)
    assert it[0] == "route" and it[2] == p["net"]
    assert IR.item_boxes(board, [it[:2]])[0][0] == "route"


def test_fixed_parts_stay_put_and_only_movable_ones_move(opamp):
    locked = set(opamp.locked_parts())
    for net, a, b in _walk_all(opamp)[:8]:
        p = opamp.iroute_plan(sli=(*a, *b), collide="nudge", partial=False)
        if not (p["ok"] and p.get("moved")):
            continue
        moved = set(p["moved"])
        assert not moved & locked
        # hold what it moved: those stay put
        q = opamp.iroute_plan(sli=(*a, *b), collide="nudge", fix=sorted(moved), partial=False)
        assert not set(q.get("moved") or {}) & moved
        # let only one other part move: nothing else does
        other = next(r.label for r in opamp.library.get_cell(opamp.current_cell_name).srefs
                     if r.label and r.label not in moved and r.label not in locked)
        q = opamp.iroute_plan(sli=(*a, *b), collide="nudge", move=[other], partial=False)
        assert set(q.get("moved") or {}) <= {other}
        assert not q.get("pushed")                    # no routes were let move
        return
    pytest.skip("no pick here needed a part moved")


def test_a_blocked_pick_can_go_part_way(opamp):
    for net, a, b in _walk_all(opamp)[:8]:
        p = opamp.iroute_plan(sli=(*a, *b), collide="walk")
        if p["ok"] or not p.get("partial"):
            continue
        q = p["partial"]
        assert q["ok"] and q["partial"] and q["got_um"] >= IR.PART_WAY_MIN
        assert q["got_um"] + q["left_um"] > q["got_um"]
        before = _state(opamp)
        r = opamp.iroute(sli=(*a, *b), collide="walk", partial=True)
        assert r["part_way"] and r["drawn"]["locked"] > 0
        assert _new_shorts(opamp) == []
        opamp.undo()
        assert _state(opamp) == before
        return
    pytest.skip("no blocked pick with a part-way route here")


def test_a_connection_between_two_track_ends_joins_the_ends():
    """Both pads already have a track running toward the other: the route
    bridges the gap between the track ends -- it does not re-draw the whole
    run from pad to pad alongside the tracks already there."""
    from hlayout.io.techfile import (load_dielectric_rules, load_route_rules,
                                     save_dielectric_rules, save_route_rules)
    s = Session.new("JOIN")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    dr = load_dielectric_rules(s.library)
    dr["layer"] = 4
    save_dielectric_rules(s.library, dr)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.rect(3, 300, 1700, 900, 2300, pin="1")
    s.rect(3, 11100, 1700, 11700, 2300, pin="2")
    s.set_net_names({"IO.1": "A", "IO.2": "A"})
    s.path(3, [(600, 2000), (600, 5000), (4000, 5000), (4000, 7000)], 300)
    s.path(3, [(11400, 2000), (11400, 5000), (8000, 5000), (8000, 7000)], 300)
    p = s.iroute_plan(sli=(4000, 5000, 8000, 5000), mode="xover")
    assert p["ok"], p.get("reason")
    tracks = [q for q in p["preview"] if q["kind"] == "track"]
    assert p["summary"]["length_um"] <= 4400, p["preview"]
    xs = [x for q in tracks for x, _y in q["points"]]
    assert min(xs) >= 3800 and max(xs) <= 8200          # between the two track ends only


def test_rip_up_keeps_a_bond_finger_where_two_tracks_meet():
    """A track runs pad - finger - pad (the finger a round land a wire bond
    lands on): ripping up one side takes the track, never the finger --
    it is not a via (no twin on the 2nd conductor) and a bond lands on it."""
    from hlayout.core.shapes import Polygon
    from hlayout.io.techfile import (load_bond_rules, load_route_rules,
                                     save_bond_rules, save_route_rules)
    s = Session.new("RF")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    br = load_bond_rules(s.library)
    br.update(layer=59, width=25, pad=75, min_length=300, max_length=4000, die_pad_layers=[58])
    save_bond_rules(s.library, br)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.rect(3, 700, 4700, 1300, 5300, pin="1")
    s.rect(3, 10700, 4700, 11300, 5300, pin="2")
    s.set_net_names({"IO.1": "A", "IO.2": "A"})
    s.path(3, [(1000, 5000), (6000, 5000)], 300, cap="round")
    s.path(3, [(6000, 5000), (11000, 5000)], 300, cap="round")
    s.cell.add_circle(3, (6000, 5000), 75, segments=32)          # the finger
    s.path(59, [(6000, 5000), (6000, 7000)], 25)                  # its bond
    before = [sh for sh in s.cell.shapes if isinstance(sh, Polygon) and sh.layer == 3]
    assert len(before) == 1
    s.iroute_ripup((3000, 5000))
    left = [sh for sh in s.cell.shapes if isinstance(sh, Polygon) and sh.layer == 3]
    assert len(left) == 1


def test_a_short_sli_from_a_track_to_a_pad_beside_it_routes():
    """The SLI runs from the side of a track to a pad 0.1 mm off it. Its
    track end belongs to the track's group (pad 1 far away), not to the
    pad it is nearest: it used to be 'already joined' and never routed."""
    from hlayout.io.techfile import (load_dielectric_rules, load_route_rules,
                                     save_dielectric_rules, save_route_rules)
    s = Session.new("NEAR")
    rr = load_route_rules(s.library)
    rr.update(layer_a=3, layer_b=5, boundary_layer=57)
    save_route_rules(s.library, rr)
    dr = load_dielectric_rules(s.library)
    dr["layer"] = 4
    save_dielectric_rules(s.library, dr)
    s.new_cell("TOP")
    s.rect(57, 0, 0, 12000, 10000)
    s.rect(3, 300, 4700, 900, 5300, pin="1")
    s.rect(3, 5700, 5255, 6300, 5855, pin="2")          # 105 um above the track
    s.set_net_names({"IO.1": "A", "IO.2": "A"})
    s.path(3, [(600, 5000), (8000, 5000)], 300)
    sl = [x for x in s.iroute_slis() if x["net"] == "A"]
    assert len(sl) == 1 and sl[0]["length"] < 200
    x = sl[0]
    p = s.iroute_plan(sli=(x["a"][0], x["a"][1], x["b"][0], x["b"][1]), mode="xover")
    assert p["ok"], p.get("reason")
    assert p["summary"]["length_um"] < 1500

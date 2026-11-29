# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interactive Route canvas tool (Phase 5), driven through a stand-in
canvas: hover, pick, preview, accept, reject, keys, whole-net, hand-off."""
import os
import shutil
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest.importorskip("shapely")
pytest.importorskip("scipy")

from hlayout.scripting import Session

try:
    import tkinter  # noqa: F401 -- the GUI package imports it
except ImportError:
    # no Tk here: load the tool module on its own (it doesn't need Tk)
    import types
    _gui = types.ModuleType("hlayout.gui")
    _gui.__path__ = [os.path.join(os.path.dirname(__file__), "..", "hlayout", "gui")]
    sys.modules.setdefault("hlayout.gui", _gui)
from hlayout.gui.iroute_tool import IRouteTool  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
PREAMP = os.path.join(ROOT, "LAYOUT_EXAMPLES", "example_pre_amp", "PRE+AMP.gds")


class FakeEvent:
    def __init__(self, x, y, shift=False, ctrl=False, alt=False):
        self.x, self.y = x, y
        self.state = (1 if shift else 0) | (4 if ctrl else 0) | (0x20000 if alt else 0)


class FakeCanvas:
    """Just what IRouteTool uses: 1 px = 10 DBU, y not flipped."""
    def __init__(self, session):
        self.session = session
        self.cell_name = session.current_cell_name
        self.scale = 0.1
        self.draw_mode = "iroute"
        self.show_sli = False
        self.route_layer_a, self.route_layer_b = session._route_layers()
        self.items, self.status, self.queue, self.binds = [], [], [], {}
        self.rerouted = None

    def to_px(self, x, y):
        return x * self.scale, y * self.scale

    def to_dbu(self, px, py):
        return px / self.scale, py / self.scale

    def _sli_signature(self):
        cell = self.session.library.get_cell(self.cell_name)
        return (len(cell.shapes), hash(tuple(sorted(str(s.bbox()) for s in cell.shapes))))

    def on_mode_status(self, msg):
        self.status.append(msg)

    def delete(self, tag):
        self.items = [i for i in self.items if i[0] != tag]

    def create_line(self, *a, **k):
        self.items.append((k.get("tags"), "line", a, k))

    def create_rectangle(self, *a, **k):
        self.items.append((k.get("tags"), "rect", a, k))

    def create_polygon(self, *a, **k):
        self.items.append((k.get("tags"), "poly", a, k))

    def create_oval(self, *a, **k):
        self.items.append((k.get("tags"), "oval", a, k))

    def after(self, ms, fn):
        self.queue.append(fn)

    def bind(self, key, fn, add=None):
        self.binds.setdefault(key, []).append(fn)

    def recalc_sli(self):
        pass

    def configure(self, **k):
        pass

    def update_idletasks(self):
        pass

    def start_reroute(self, a, b, layer, net=None):
        self.rerouted = (a, b, layer, net)
        self.draw_mode = "route"

    def pump(self, timeout=30):
        t = time.time()
        while self.queue and time.time() - t < timeout:
            fn = self.queue.pop(0)
            fn()
            time.sleep(0.01)


class FakeApp:
    def __init__(self, session):
        self.session = session
        self.canvas = FakeCanvas(session)
        self.refreshed = 0

    def refresh_all(self):
        self.refreshed += 1


@pytest.fixture
def tool(tmp_path):
    if not os.path.isfile(PREAMP):
        pytest.skip("PRE+AMP example not present")
    dst = tmp_path / "PRE+AMP.gds"
    shutil.copy(PREAMP, dst)
    if os.path.isfile(PREAMP + ".hlaux"):
        shutil.copy(PREAMP + ".hlaux", str(dst) + ".hlaux")
    s = Session.open_design(str(dst))
    s.unroute()
    app = FakeApp(s)
    t = IRouteTool(app)
    t.activate()
    return t


def _mid_px(t, s):
    c = t.canvas
    return c.to_px((s["a"][0] + s["b"][0]) / 2, (s["a"][1] + s["b"][1]) / 2)


def test_hover_lights_the_nearest_sli(tool):
    s = tool.slis()[0]
    tool.motion(*tool.canvas.to_dbu(*_mid_px(tool, s)))
    assert tool.hover is not None and tool.hover["net"] == s["net"]
    assert any(i[0] == "iroute" for i in tool.canvas.items)
    assert tool.canvas.show_sli


def test_click_previews_then_enter_accepts_and_locks(tool):
    s = tool.session
    n0 = len(s.iroute_slis())
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    assert tool.busy
    tool.canvas.pump()
    assert tool.plan is not None and tool.plan["ok"]
    assert len(s.iroute_slis()) == n0                 # preview only
    assert any(i[0] == "iroute" and i[1] == "line" for i in tool.canvas.items)
    tool.accept()
    assert tool.plan is None
    assert len(s.iroute_slis()) == n0 - 1
    assert s.iroute_locked() > 0
    assert tool.app.refreshed == 1
    s.undo()
    assert len(s.iroute_slis()) == n0


def test_click_on_the_preview_accepts_too(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    n0 = len(tool.session.iroute_slis())
    tool.click(FakeEvent(0, 0))
    assert len(tool.session.iroute_slis()) == n0 - 1


def test_esc_rejects_the_preview_then_leaves(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    assert tool.escape() is True and tool.plan is None
    assert not any(i[0] == "iroute" and i[1] == "line" and i[3].get("width", 0) > 4
                   for i in tool.canvas.items)
    assert tool.escape() is False


def test_a_stale_answer_is_dropped(tool):
    sl = tool.slis()
    tool.click(FakeEvent(*_mid_px(tool, sl[0])))
    tool.escape()                                     # rejected while it ran
    tool.canvas.pump()
    assert tool.plan is None


def test_m_and_s_cycle_and_replan(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    tool.cycle_mode()
    assert tool.mode == "2layer" and tool.busy
    tool.canvas.pump()
    tool.cycle_collide()
    assert tool.collide == "shove"
    tool.canvas.pump()
    assert tool.plan is None or tool.plan["mode"] in ("2layer",)


def test_a_design_change_after_planning_replans(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    other = tool.slis()[1]
    tool.session.iroute(sli=(*other["a"], *other["b"]))   # someone else edits
    tool.accept()
    assert tool.busy and "changed" in tool.canvas.status[-2]


def test_shift_click_routes_the_whole_net_as_one_undo_step(tool):
    s = tool.session
    nets = {}
    for x in tool.slis():
        nets.setdefault(x["net"], []).append(x)
    net, xs = max(nets.items(), key=lambda kv: len(kv[1]))
    n0 = len(s.iroute_slis())
    tool.click(FakeEvent(*_mid_px(tool, xs[0]), shift=True))
    left = [x for x in s.iroute_slis() if x["net"] == net]
    assert len(left) < len(xs)
    s.undo()
    assert len(s.iroute_slis()) == n0


def test_f2_hands_the_sli_to_route_mode(tool):
    x = tool.slis()[0]
    tool.motion(*tool.canvas.to_dbu(*_mid_px(tool, x)))
    tool.hand_off()
    a, b, layer, net = tool.canvas.rerouted
    assert net == x["net"] and layer == tool.canvas.route_layer_a


def test_auto_advance_lights_the_next_sli_of_the_net(tool):
    nets = {}
    for x in tool.slis():
        nets.setdefault(x["net"], []).append(x)
    net, xs = max(nets.items(), key=lambda kv: len(kv[1]))
    tool.click(FakeEvent(*_mid_px(tool, xs[0])))
    tool.canvas.pump()
    if not tool.plan:
        pytest.skip("first SLI did not route")
    tool.accept()
    assert tool.hover is not None and tool.hover["net"] == net


def _first_routable(tool, need_bend=False):
    for x in sorted(tool.slis(), key=lambda x: -x["length"])[5:25]:
        tool.click(FakeEvent(*_mid_px(tool, x)))
        tool.canvas.pump()
        if tool.plan and (not need_bend or any(len(q["points"]) >= 3 for q in tool.plan["preview"]
                                               if q["kind"] == "track")):
            return x
        tool.escape()
    pytest.skip("no routable SLI")


def test_tab_finds_a_different_route_and_shift_tab_goes_back(tool):
    _first_routable(tool)
    first = tool.plan
    tool.next_alt()
    tool.canvas.pump()
    assert len(tool.alts) == 2 and tool.plan is not first
    pts = lambda p: [q["points"] for q in p["preview"] if q["kind"] == "track"]
    assert pts(tool.plan) != pts(first)
    tool.prev_alt()
    assert tool.plan is first
    n0 = len(tool.session.iroute_slis())
    tool.next_alt()                                    # back to the 2nd, already found
    assert tool.plan is tool.alts[1]
    tool.accept()
    assert len(tool.session.iroute_slis()) == n0 - 1


def test_shift_click_adds_a_waypoint_the_route_passes(tool):
    _first_routable(tool)
    tool.next_alt()
    tool.canvas.pump()
    tr = [q for q in tool.plan["preview"] if q["kind"] == "track"][0]["points"]
    wp = tr[len(tr) // 2]
    tool.escape()                                      # keep the pick, drop the preview
    tool.picked = tool.picked or tool.hover
    tool.canvas.snap_dbu = 0
    tool.click(FakeEvent(*tool.canvas.to_px(*wp), shift=True))
    tool.canvas.pump()
    assert tool.waypoints == [tuple(map(float, wp))] or tool.waypoints == [wp]
    if tool.plan is None:
        pytest.skip("waypoint not reachable here")
    assert any(tuple(map(round, wp)) in [tuple(map(round, q)) for q in t["points"]]
               for t in tool.plan["preview"] if t["kind"] == "track")
    assert any(i[1] == "poly" for i in tool.canvas.items)      # the waypoint marker
    tool.drop_waypoint()
    assert tool.waypoints == []
    tool.canvas.pump()


def test_width_changes_the_track(tool):
    _first_routable(tool)
    tool.set_width(500)
    tool.canvas.pump()
    if tool.plan is None:
        pytest.skip("no room at 500 um")
    assert {q["width"] for q in tool.plan["preview"] if q["kind"] == "track"} == {500}


def test_ctrl_click_rips_up_a_route_and_the_status_counts(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    tool.accept()
    n = len(tool.session.iroute_slis())
    assert f"{n} SLI" in tool.canvas.status[-1]
    tr = [q for q in tool.alts[-1]["preview"] if q["kind"] == "track"][0]["points"] \
        if tool.alts else None
    p = tool.session.iroute_plan(sli=(*tool.slis()[0]["a"], *tool.slis()[0]["b"]))
    tool.session.iroute_commit(p)
    tr = [q for q in p["preview"] if q["kind"] == "track"][0]["points"]
    m = ((tr[0][0] + tr[1][0]) / 2, (tr[0][1] + tr[1][1]) / 2)
    n1 = len(tool.session.iroute_slis())
    tool.click(FakeEvent(*tool.canvas.to_px(*m), ctrl=True))
    assert len(tool.session.iroute_slis()) == n1 + 1
    assert "Ripped up" in tool.canvas.status[-1] and "left" in tool.canvas.status[-1]


def test_rip_up_mode_rips_on_a_plain_click(tool):
    p = tool.session.iroute_plan(sli=(*tool.slis()[0]["a"], *tool.slis()[0]["b"]))
    tool.session.iroute_commit(p)
    tr = [q for q in p["preview"] if q["kind"] == "track"][0]["points"]
    m = ((tr[0][0] + tr[1][0]) / 2, (tr[0][1] + tr[1][1]) / 2)
    tool.rip_mode = True
    assert "Rip Up One Connection" in tool.hint()
    n1 = len(tool.session.iroute_slis())
    tool.click(FakeEvent(*tool.canvas.to_px(*m)))
    assert len(tool.session.iroute_slis()) == n1 + 1


def test_alt_click_marks_a_part_movable_fixed_then_clear(tool):
    from hlayout.gui.iroute_tool import MOVABLE_COLOR, FIXED_COLOR
    from hlayout.scripting.hybridroute import _world_bbox
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    cell = tool.session.library.get_cell(tool.canvas.cell_name)
    ref = min((r for r in cell.srefs if r.label), key=lambda r: (
        (_world_bbox(tool.session.library, r)[2] - _world_bbox(tool.session.library, r)[0]) *
        (_world_bbox(tool.session.library, r)[3] - _world_bbox(tool.session.library, r)[1])))
    bb = _world_bbox(tool.session.library, ref)
    px = tool.canvas.to_px((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2)
    tool.click(FakeEvent(*px, alt=True))
    assert tool.movable == {("part", ref.label)} and "may move" in tool.canvas.status[-1]
    tool.canvas.pump()
    assert any(i[1] == "rect" and i[3].get("outline") == MOVABLE_COLOR for i in tool.canvas.items)
    assert "may move: " + ref.label in tool.hint()
    tool.click(FakeEvent(*px, alt=True))
    assert tool.fixed == {("part", ref.label)} and not tool.movable
    tool.canvas.pump()
    assert any(i[1] == "rect" and i[3].get("outline") == FIXED_COLOR for i in tool.canvas.items)
    tool.click(FakeEvent(*px, alt=True))
    assert not tool.fixed and not tool.movable
    tool.click(FakeEvent(*px, alt=True))
    tool.clear_marks()
    assert not tool.movable
    tool.canvas.pump()


def test_marks_reset_on_a_new_pick_and_pass_to_the_plan(tool):
    x = tool.slis()[0]
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    tool.movable = {("part", "NOPE")}
    tool.start(tool.picked)
    tool.canvas.pump()
    assert tool.plan is not None or tool.canvas.status
    tool.accept()
    assert not tool.movable and not tool.fixed


def test_a_failed_pick_previews_part_way_and_enter_accepts(tool, monkeypatch):
    from hlayout.scripting import iroute as IR
    real = IR.plan

    def fake(session, **kw):
        p = real(session, **kw)
        if p["ok"]:
            q = dict(p, partial=True, stop=p["b"], frm=p["a"], got_um=900, left_um=600)
            p = dict(p, ok=False, reason="blocked", partial=q)
        return p
    monkeypatch.setattr(IR, "plan", fake)
    x = tool.slis()[0]
    n = len(tool.session.iroute_slis())
    tool.click(FakeEvent(*_mid_px(tool, x)))
    tool.canvas.pump()
    assert tool.partial and "Part way: 0.90 of 1.50 mm" in tool.canvas.status[-1]
    assert any(i[1] == "oval" for i in tool.canvas.items)
    tool.accept()
    assert "routed part way" in tool.canvas.status[-1]
    assert not tool.partial and len(tool.session.iroute_slis()) <= n

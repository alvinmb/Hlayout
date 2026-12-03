# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interactive Route: the canvas tool (Edit > Interactive Route, IROUTE).

Hover an SLI -- the nearest one lights up; click it -- it is routed in a
worker thread and shown as a preview (tracks in their layer's colour,
crossovers with their dielectric strip outlined, jumpers as a bond line,
routes it pushes aside drawn dashed, parts it moves outlined in violet
where they were and where they go); Enter or a click accepts (one undo
step, locked), Esc rejects. While it waits: Tab / Shift+Tab steps
through alternative routes (each keeps off the ones before), Shift+click
on the board adds a waypoint the route must pass through (Backspace takes
the last one off), W sets the track width, M cycles the layer mode
(auto / 2layer / xover / jumper), S the collision mode (nudge: shove,
then move parts / shove: routes only / walk),
F2 hands the connection to Route mode to finish by hand, A turns
auto-advance on and off (after an accept the next SLI of the same net is
lit up). With no SLI picked, Shift+click on an SLI routes its whole net
in one go (one undo step). Ctrl+click on a track or route rips up that one
connection (one undo step; its SLI comes back). The status bar always
says how many SLIs are left. Edit > Rip Up One Connection opens the tool
in rip-up mode: a plain click rips up.

Directing what moves: with an SLI picked, Alt+click a part or an
interactive route to mark it movable (green), then fixed (red), then
unmarked; C clears the marks. With anything marked movable only those may
move (shove pushes only those routes, nudge moves only those parts);
fixed ones never move. Each change routes the pick again.

Part way: when the pick can't get all the way, the preview shows how far
it can get (its loose end ringed) and Enter / a click accepts that much;
the rest stays an SLI. Everything is done by the Session (iroute_plan / iroute_commit),
so the preview is exactly what the accept draws.

The canvas only forwards to this tool when draw_mode == "iroute"; App
sets canvas.iroute_tool.
"""
import math
import threading

from ..core.errors import LayoutError
from ..core.units import dbu_to_mm

MODES = ("auto", "2layer", "xover", "jumper")
COLLIDE = ("nudge", "shove", "walk")
HOVER_PX = 8
COND1_COLOR = "#ffb300"
COND2_COLOR = "#00e5ff"
JUMPER_COLOR = "#ff4081"
HOVER_COLOR = "#ffffff"
MOVE_COLOR = "#b388ff"
MOVABLE_COLOR = "#00e676"
FIXED_COLOR = "#ff1744"
ALT_MASK = 0x20008       # Alt: 0x20000 on Windows, Mod1 0x0008 on X11


def _pt_seg(px, py, ax, ay, bx, by):
    ux, uy = bx - ax, by - ay
    L2 = ux * ux + uy * uy
    if L2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * ux + (py - ay) * uy) / L2))
    return math.hypot(px - (ax + t * ux), py - (ay + t * uy))


class IRouteTool:
    def __init__(self, app):
        self.app = app
        self.mode = "auto"
        self.collide = "nudge"
        self.rip_mode = False      # Edit > Rip Up One Connection: a click rips up
        self.auto_advance = True
        self._bound = False
        self._slis = None
        self._slis_sig = None
        self.reset()

    # --- plumbing -------------------------------------------------------------------
    @property
    def canvas(self):
        return self.app.canvas

    @property
    def session(self):
        return self.app.session

    def reset(self):
        self.hover = None          # the SLI under the cursor
        self.picked = None         # the SLI being routed / previewed
        self.plan = None           # its plan (ok)
        self.busy = False
        self.gen = 0               # bumped to drop a worker's stale answer
        self._plan_sig = None
        self.alts = []             # the routes found for the pick (Tab)
        self.alt_i = 0
        self.waypoints = []        # points the route must pass through
        self.width = None          # track width (DBU); None = the net's
        self.movable = set()       # ("part", ref) / ("route", id) the user lets move
        self.fixed = set()         # ... and holds still
        self.partial = False       # the preview only goes part way

    def _say(self, msg):
        self.canvas.on_mode_status(msg)
        sync = getattr(self.app, "_sync_iroute_bar", None)
        if sync is not None:
            sync()

    def activate(self):
        c = self.canvas
        self.reset()
        c.show_sli = True
        if not self._bound:
            for key, fn in (("<m>", self.cycle_mode), ("<M>", self.cycle_mode),
                            ("<s>", self.cycle_collide), ("<S>", self.cycle_collide),
                            ("<a>", self.toggle_advance), ("<A>", self.toggle_advance),
                            ("<w>", self.ask_width), ("<W>", self.ask_width),
                            ("<c>", self.clear_marks), ("<C>", self.clear_marks),
                            ("<Tab>", self.next_alt), ("<Shift-Tab>", self.prev_alt),
                            ("<ISO_Left_Tab>", self.prev_alt),
                            ("<BackSpace>", self.drop_waypoint), ("<F2>", self.hand_off)):
                c.bind(key, lambda e, fn=fn: fn() if self.canvas.draw_mode == "iroute" else None,
                       add="+")
            self._bound = True

    def deactivate(self):
        self.gen += 1
        self.reset()
        self.rip_mode = False
        self.canvas.delete("iroute")

    def left(self):
        """'n SLIs left' for the status bar."""
        n = len(self.slis())
        return f"{n} SLI{'' if n == 1 else 's'} left"

    def hint(self):
        if self.rip_mode:
            return (f"Rip Up One Connection: click a track or route to take that one "
                    f"connection out (Ctrl+Z puts it back) -- {self.left()}; Esc leaves")
        adv = "on" if self.auto_advance else "off"
        if self.width:
            wd = f", width {dbu_to_mm(self.width):g} mm (W)"
        else:
            try:
                R = self.app.session.freerouting_rules()
                wd = (f", width {dbu_to_mm(float(R['signal_width'])):g} / power "
                      f"{dbu_to_mm(float(R['power_width'])):g} mm (Autoroute)")
            except Exception:
                wd = ""
        marks = ""
        if self.movable or self.fixed:
            marks = (f"; may move: {self._names(self.movable) or 'nothing'}"
                     f"; fixed: {self._names(self.fixed) or 'nothing'}")
        return (f"Interactive Route ({self.mode}, {self.collide}{wd}{marks}) -- {self.left()}: "
                f"click an SLI to route it, Ctrl+click a track to rip it up, "
                f"Alt+click a part or route to let it move / hold it (C clears), "
                f"Shift+click an SLI routes its whole net; Enter/click accepts, Esc rejects; "
                f"Tab another route, Shift+click a waypoint, W width, M mode, S shove/walk, "
                f"A auto-advance ({adv}), F2 finish by hand")

    # --- the SLIs -------------------------------------------------------------------
    def slis(self):
        c = self.canvas
        sig = c._sli_signature()
        if self._slis is None or sig != self._slis_sig:
            try:
                self._slis = self.session.iroute_slis(cell_name=c.cell_name)
            except LayoutError:
                self._slis = []
            self._slis_sig = sig
        return self._slis

    def nearest(self, x, y, net=None):
        tol = HOVER_PX / max(self.canvas.scale, 1e-9)
        best, bd = None, tol
        for s in self.slis():
            if net and s["net"] != net:
                continue
            d = _pt_seg(x, y, *s["a"], *s["b"])
            if d <= bd:
                best, bd = s, d
        return best

    # --- events (forwarded by the canvas) -----------------------------------------
    def motion(self, x, y):
        if self.busy or self.plan is not None or self.rip_mode:
            return
        h = self.nearest(x, y)
        if h is not self.hover:
            self.hover = h
            self.draw()
            if h is not None:
                self._say(f"{h['net']}: {h['length'] / 1000:.2f} mm SLI -- click to route "
                          f"({self.mode}, {self.collide}); Shift+click routes the whole net")

    def click(self, e):
        x, y = self.canvas.to_dbu(e.x, e.y)
        shift = bool(e.state & 0x0001)
        ctrl = bool(e.state & 0x0004)
        alt = bool(e.state & ALT_MASK)
        if alt and not self.rip_mode:
            self.mark(x, y)
            return
        if self.rip_mode or (ctrl and self.plan is None and not self.busy):
            self.rip_up(x, y)
            return
        if self.plan is not None and not shift:
            self.accept()
            return
        if shift and self.picked is not None:
            self.add_waypoint(x, y)
            return
        s = self.nearest(x, y)
        if s is None:
            self._say("Interactive Route: no SLI there -- click on a yellow line")
            return
        if shift:
            self.route_net(s["net"])
        else:
            self.start(s)

    def escape(self) -> bool:
        """Esc: drop the preview or the running route (True), or nothing
        to drop -- the canvas leaves the tool (False)."""
        if self.plan is not None or self.busy:
            self.gen += 1
            self.plan, self.busy = None, False
            self.draw()
            self._say("Interactive Route: rejected -- " + self.hint())
            return True
        return False

    # --- planning (worker thread) -------------------------------------------------
    def start(self, s, alt=False):
        """Route SLI ``s`` in the background; ``alt``: another route for it,
        keeping off the ones already found (Tab)."""
        self.gen += 1
        gen = self.gen
        if s is not self.picked:
            self.waypoints = []
            self.movable, self.fixed = set(), set()
        if not alt:
            self.alts, self.alt_i = [], 0
            self.plan = None
        self.picked, self.busy = s, True
        self.hover = s
        self._plan_sig = self.canvas._sli_signature()
        self.draw()
        self._say(f"{'Looking for another route for' if alt else 'Routing'} {s['net']} "
                  f"({self.mode}, {self.collide})...")
        box = {}
        session, cell = self.session, self.canvas.cell_name
        kw = {"mode": self.mode, "collide": self.collide, "cell_name": cell, "width": self.width,
              "waypoints": list(self.waypoints) or None,
              "move": sorted(self.movable) or None, "fix": sorted(self.fixed) or None,
              "avoid": [a["preview"] for a in self.alts] if alt else None}

        def work():
            try:
                box["p"] = session.iroute_plan(sli=(*s["a"], *s["b"]), **kw)
            except Exception as ex:          # shown in the status bar
                box["err"] = ex
        threading.Thread(target=work, daemon=True).start()
        self.canvas.after(40, lambda: self._poll(gen, box, alt))

    def _poll(self, gen, box, alt=False):
        if gen != self.gen:
            return                          # rejected / another pick since
        if not box:
            self.canvas.after(40, lambda: self._poll(gen, box, alt))
            return
        self.busy = False
        if "err" in box:
            self._say(f"Interactive Route: {box['err']}")
            self.draw()
            return
        p = box["p"]
        self.partial = False
        if not p["ok"] and p.get("partial") and not alt:
            q = p["partial"]
            self.plan, self.partial = q, True
            self.alts, self.alt_i = [q], 0
            self.draw()
            self._say(f"{p['net']}: can't get all the way ({p['reason']}). Part way: "
                      f"{q['got_um'] / 1000:.2f} of {(q['got_um'] + q['left_um']) / 1000:.2f} mm, "
                      f"loose end ringed -- Enter/click accepts it part way, Esc rejects; "
                      f"Alt+click parts/routes to let them move")
            return
        if not p["ok"]:
            if alt and self.alts:
                self.draw()
                self._say(f"{p['net']}: no other route found -- showing route {self.alt_i + 1} "
                          f"of {len(self.alts)} (Shift+Tab steps back)")
                return
            self.plan = None
            self.draw()
            self._say(f"{p['net']}: not routed ({p['mode']}, {self.collide}) -- {p['reason']}. "
                      "M / S another mode, Backspace drops a waypoint, F2 finish it by hand")
            return
        self.alts.append(p)
        self.alt_i = len(self.alts) - 1
        self.plan = p
        self.draw()
        sm = p["summary"]
        push = (f"; pushes {', '.join(dict.fromkeys(p['pushed']))}" if p.get("pushed") else "")
        self._say(self._plan_text(p))

    def _plan_text(self, p):
        sm = p["summary"]
        push = (f"; pushes {', '.join(dict.fromkeys(p['pushed']))}" if p.get("pushed") else "")
        if p.get("moved"):
            push += "; moves " + ", ".join(f"{r} {dx / 1000:+.2f},{dy / 1000:+.2f} mm"
                                           for r, (dx, dy) in p["moved"].items())
        wps = f", through {len(self.waypoints)} waypoint(s)" if self.waypoints else ""
        alt = f" [route {self.alt_i + 1} of {len(self.alts)}]" if len(self.alts) > 1 else ""
        return (f"{p['net']}{alt} ({p['mode']}, {p['time_s']:.2f} s): {sm['length_um'] / 1000:.2f} mm, "
                f"{sm['bends']} bend(s), {sm['vias']} via(s), {sm['crossovers']} crossover(s), "
                f"{sm['jumpers']} jumper(s){push}{wps} -- Enter/click accepts, Esc rejects, "
                f"Tab another route")

    def accept(self):
        p = self.plan
        if p is None:
            return
        c = self.canvas
        if c._sli_signature() != self._plan_sig:
            self._say("The design changed since this route was planned -- routing it again")
            self.start(self.picked)
            return
        try:
            d = self.session.iroute_commit(p)
        except LayoutError as ex:
            self._say(f"Interactive Route: {ex}")
            return
        net = p["net"]
        part_way = self.partial
        self.plan, self.picked, self.partial = None, None, False
        self.movable, self.fixed = set(), set()
        c.recalc_sli()
        self.app.refresh_all()
        nxt = None
        if self.auto_advance:
            ax, ay = p["b"]
            cand = [s for s in self.slis() if s["net"] == net]
            if cand:
                nxt = min(cand, key=lambda s: min(math.hypot(s["a"][0] - ax, s["a"][1] - ay),
                                                  math.hypot(s["b"][0] - ax, s["b"][1] - ay)))
        self.hover = nxt
        self.draw()
        push = f", pushed {len(d.get('pushed') or [])} route(s)" if d.get("pushed") else ""
        if d.get("moved"):
            push += f", moved {', '.join(d['moved'])}"
        self._say(f"{net} routed{' part way' if part_way else ''} and locked "
                  f"({d['locked']} shape(s){push}) -- {self.left()}; "
                  "Ctrl+Z undoes" + (f"; next SLI of {net} lit -- click it" if nxt else ""))

    def rip_up(self, x, y):
        """Ctrl+click (or a click in rip-up mode): take out the one
        connection under (x, y) -- one undo step; its SLI comes back."""
        tol = max(50.0, HOVER_PX / max(self.canvas.scale, 1e-9))
        try:
            r = self.session.iroute_ripup((x, y), cell_name=self.canvas.cell_name, tol=tol)
        except LayoutError as ex:
            self._say(f"Rip up: {ex}")
            return
        self.canvas.recalc_sli()
        self.app.refresh_all()
        self.draw()
        what = ("its interactive route" if r["kind"] == "route" else
                f"{r['removed']} track(s)" + (f", {len(r['vias'])} via(s)" if r.get("vias") else ""))
        self._say(f"Ripped up one connection of {r.get('net') or 'the net'} ({what}) -- "
                  f"{self.left()}; Ctrl+Z puts it back")

    def route_net(self, net):
        """Shift+click: every SLI of ``net``, one after another, as one undo
        step (in the foreground: each pick builds on the last)."""
        c, s = self.canvas, self.session
        self.gen += 1
        self.plan, self.busy = None, False
        done, failed = 0, []
        c.configure(cursor="watch")
        c.update_idletasks()
        try:
            with s._batch():
                seen = set()
                while True:
                    cand = [x for x in s.iroute_slis(cell_name=c.cell_name, net=net)
                            if (tuple(map(round, x["a"])), tuple(map(round, x["b"]))) not in seen]
                    cand = [x for x in cand if x["net"] == net]
                    if not cand:
                        break
                    x = cand[0]
                    seen.add((tuple(map(round, x["a"])), tuple(map(round, x["b"]))))
                    p = s.iroute_plan(sli=(*x["a"], *x["b"]), mode=self.mode,
                                      collide=self.collide, cell_name=c.cell_name)
                    if p["ok"]:
                        s.iroute_commit(p)
                        done += 1
                    else:
                        failed.append(p["reason"])
        except LayoutError as ex:
            self._say(f"Interactive Route: {ex}")
        finally:
            c.configure(cursor="crosshair")
        c.recalc_sli()
        self.app.refresh_all()
        self.draw()
        self._say(f"{net}: {done} connection(s) routed" +
                  (f", {len(failed)} not ({failed[0]})" if failed else "") +
                  f" -- {self.left()}; Ctrl+Z undoes the whole net")

    # --- keys ---------------------------------------------------------------------
    def _again(self):
        if self.picked is not None and not self.busy:
            self.start(self.picked)
        else:
            self._say(self.hint())

    def cycle_mode(self):
        self.mode = MODES[(MODES.index(self.mode) + 1) % len(MODES)]
        self._again()

    def cycle_collide(self):
        self.collide = COLLIDE[(COLLIDE.index(self.collide) + 1) % len(COLLIDE)]
        self._again()

    def _names(self, items):
        out = []
        routes = None
        for kind, ident in sorted(items):
            if kind == "part":
                out.append(ident)
            else:
                if routes is None:
                    from ..scripting.iroute import live_routes
                    routes = live_routes(self.session, self.canvas.cell_name)
                out.append(f"route {routes[ident]['net']}" if ident in routes else "route")
        return ", ".join(out)

    def mark(self, x, y):
        """Alt+click: a part or an interactive route goes movable -> fixed
        -> unmarked; the pick is routed again with the new say."""
        from ..scripting.iroute import item_at
        tol = max(50.0, HOVER_PX / max(self.canvas.scale, 1e-9))
        it = item_at(self.session, (x, y), cell_name=self.canvas.cell_name, tol=tol)
        if it is None:
            self._say("Alt+click on a part or an interactive route to let it move or hold it")
            return
        kind, ident, label = it
        if kind == "track":
            self._say("That track isn't an interactive route -- only parts and interactive "
                      "routes can be moved (Ctrl+click rips it up)")
            return
        key = (kind, ident)
        if key in self.movable:
            self.movable.discard(key)
            self.fixed.add(key)
            state = "fixed"
        elif key in self.fixed:
            self.fixed.discard(key)
            state = "unmarked"
        else:
            self.movable.add(key)
            state = "may move"
        self.draw()
        if self.picked is not None and not self.busy:
            self.start(self.picked)
        self._say(f"{'Route ' + label if kind == 'route' else label}: {state} -- " + self.hint())

    def clear_marks(self):
        self.movable, self.fixed = set(), set()
        self.draw()
        if self.picked is not None and not self.busy:
            self.start(self.picked)
        else:
            self._say(self.hint())

    def next_alt(self):
        """Tab: the next route found for the pick, or look for a new one."""
        if self.picked is None or self.busy or not self.alts:
            return "break"
        if self.alt_i < len(self.alts) - 1:
            self.alt_i += 1
            self.plan = self.alts[self.alt_i]
            self.draw()
            self._say(self._plan_text(self.plan))
        else:
            self.start(self.picked, alt=True)
        return "break"

    def prev_alt(self):
        if self.alts and self.alt_i > 0 and not self.busy:
            self.alt_i -= 1
            self.plan = self.alts[self.alt_i]
            self.draw()
            self._say(self._plan_text(self.plan))
        return "break"

    def add_waypoint(self, x, y):
        """Shift+click with an SLI picked: the route must pass through here."""
        g = getattr(self.canvas, "snap_dbu", 0) or 0
        if g > 0:
            x, y = round(x / g) * g, round(y / g) * g
        self.waypoints.append((x, y))
        self.start(self.picked)

    def drop_waypoint(self):
        if self.waypoints and self.picked is not None:
            self.waypoints.pop()
            self.start(self.picked)
        return "break"

    def set_width(self, w):
        """Track width in DBU for the next routes (None: the net's own)."""
        self.width = int(round(w)) if w else None
        if self.picked is not None and not self.busy:
            self.start(self.picked)
        else:
            self._say(self.hint())

    def auto_width(self, net=None) -> float:
        """The Autoroute track width (DBU) for ``net``: the power width for
        a power net, else the signal width."""
        R = self.app.session.freerouting_rules()
        power = {str(n).strip().upper() for n in (R.get("power_nets") or [])}
        key = "power_width" if net and str(net).strip().upper() in power else "signal_width"
        return float(R.get(key) or R.get("signal_width") or 300)

    def ask_width(self):
        net = (self.picked or self.hover or {}).get("net")
        try:
            from tkinter import simpledialog
            auto = self.auto_width(net)
            cur = dbu_to_mm(self.width) if self.width else dbu_to_mm(auto)
            v = simpledialog.askfloat(
                "Interactive Route",
                f"Track width, mm (Autoroute: {dbu_to_mm(auto):g} mm"
                + (f" for {net}" if net else "") + "; 0 = follow Autoroute):",
                initialvalue=cur, minvalue=0, parent=self.canvas)
        except Exception:
            return
        if v is not None:
            # the Autoroute width itself: keep following Autoroute (power nets
            # then still get the power width)
            w = v * 1000.0
            self.set_width(None if v <= 0 or abs(w - auto) < 0.5 else w)

    def toggle_advance(self):
        self.auto_advance = not self.auto_advance
        self._say(self.hint())

    def hand_off(self):
        s = self.picked or self.hover
        if s is None:
            self._say("F2: pick an SLI first")
            return
        c = self.canvas
        self.gen += 1
        self.reset()
        c.delete("iroute")
        c.start_reroute(s["a"], s["b"], c.route_layer_a, net=s["net"])

    # --- drawing (after every canvas redraw) --------------------------------------
    def draw(self):
        c = self.canvas
        c.delete("iroute")
        if c.draw_mode != "iroute":
            return
        sc = c.scale
        if self.hover is not None and self.plan is None:
            a, b = c.to_px(*self.hover["a"]), c.to_px(*self.hover["b"])
            c.create_line(*a, *b, fill=HOVER_COLOR, width=4 if not self.busy else 2,
                          dash=(6, 3) if self.busy else None, tags="iroute")
        if self.movable or self.fixed:
            from ..scripting.iroute import item_boxes
            for keys, col in ((self.movable, MOVABLE_COLOR), (self.fixed, FIXED_COLOR)):
                for _k, _i, bb in item_boxes(self.session, keys, cell_name=c.cell_name):
                    x0, y0 = c.to_px(bb[0], bb[1])
                    x1, y1 = c.to_px(bb[2], bb[3])
                    c.create_rectangle(x0, y0, x1, y1, outline=col, width=2, tags="iroute")
        for (wx, wy) in self.waypoints:
            x, y = c.to_px(wx, wy)
            c.create_polygon(x, y - 6, x + 6, y, x, y + 6, x - 6, y, outline=HOVER_COLOR,
                             fill="", width=2, tags="iroute")
        p = self.plan
        if p is None:
            return
        if self.partial and p.get("stop"):
            x, y = c.to_px(*p["stop"])
            c.create_oval(x - 9, y - 9, x + 9, y + 9, outline=FIXED_COLOR, width=2,
                          dash=(3, 2), tags="iroute")
        la, lb = self.session._route_layers()
        for q in p["preview"]:
            dash = (5, 3) if q.get("pushed") else None
            if q["kind"] == "move":
                x0, y0 = c.to_px(q["from"][0], q["from"][1])
                x1, y1 = c.to_px(q["from"][2], q["from"][3])
                c.create_rectangle(x0, y0, x1, y1, outline=MOVE_COLOR, dash=(2, 3), tags="iroute")
                x0, y0 = c.to_px(q["box"][0], q["box"][1])
                x1, y1 = c.to_px(q["box"][2], q["box"][3])
                c.create_rectangle(x0, y0, x1, y1, outline=MOVE_COLOR, width=2, tags="iroute")
                continue
            if q["kind"] in ("via", "land"):
                x, y = c.to_px(*q["at"])
                h = max(3.0, q["width"] * sc / 2.0)
                col = COND1_COLOR if q["layer"] == la or q["kind"] == "via" else COND2_COLOR
                c.create_rectangle(x - h, y - h, x + h, y + h, outline=col, width=2,
                                   dash=dash, tags="iroute")
                continue
            pts = [v for pt in q["points"] for v in c.to_px(*pt)]
            if len(pts) < 4:
                continue
            if q["kind"] == "jumper":
                c.create_line(*pts, fill=JUMPER_COLOR, width=2, dash=dash, tags="iroute")
                continue
            w = max(2.0, q["width"] * sc)
            if q["kind"] == "crossover":
                dw = max(w + 2, (q.get("diel_width") or 0) * sc)
                c.create_line(*pts, fill="", width=dw, tags="iroute")
                c.create_line(*pts, fill="#2e7d32", width=dw, stipple="gray25", tags="iroute")
                c.create_line(*pts, fill=COND2_COLOR, width=w, capstyle="projecting",
                              dash=dash, tags="iroute")
                continue
            col = COND1_COLOR if q["layer"] == la else COND2_COLOR
            c.create_line(*pts, fill=col, width=w, capstyle="round", joinstyle="miter",
                          dash=dash, tags="iroute")

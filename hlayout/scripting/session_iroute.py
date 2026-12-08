# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Session methods for interactive routing (IROUTE) -- see iroute.py."""
from typing import Optional

from . import iroute as _ir


class IRouteMixin:
    def move_sli_end(self, at, to, cell_name: Optional[str] = None, tol: float = 100.0) -> dict:
        """Edit > Move SLI End: the end of the SLI nearest ``at`` moves to
        ``to`` -- another point on the same copper (track, pad, finger
        group). The SLI is drawn from there and Interactive Route starts
        the route there. One undo step. See hlayout.scripting.sli_anchor."""
        from .sli_anchor import move_end
        return move_end(self, at, to, cell_name=cell_name, tol=tol)

    def clear_sli_ends(self, cell_name: Optional[str] = None, net: Optional[str] = None) -> int:
        """Forget SLI ends chosen by hand (one net's, or all in the cell):
        the SLIs go back to the nearest points. One undo step."""
        from .sli_anchor import clear
        return clear(self, cell_name=cell_name, net=net)

    def iroute_slis(self, cell_name: Optional[str] = None, net: Optional[str] = None) -> list:
        """Every unrouted SLI, shortest first: [{"net", "a", "b", "length"}]
        (world DBU)."""
        return _ir.slis(self, cell_name=cell_name, net=net)

    def iroute_plan(self, at=None, sli=None, net: Optional[str] = None, mode: str = "auto",
                    cell_name: Optional[str] = None, on_line=None, cancel=None,
                    collide: str = "nudge", width: Optional[float] = None, avoid=None,
                    waypoints=None, move=None, fix=None, partial: bool = True) -> dict:
        """Route one SLI without drawing it: the SLI nearest the point ``at``,
        the one with ends ``sli`` = (x0, y0, x1, y1), or the shortest of
        ``net``. ``mode``: auto | 2layer | xover | jumper. ``collide``: nudge
        (push other nets' interactive routes aside when walking round fails,
        then move unlocked parts), shove (routes only) or walk. ``width`` (DBU) the track width; ``avoid`` earlier plans'
        previews to keep off (an alternative route); ``waypoints`` [(x, y)]
        to pass through in order. ``move`` / ``fix``: parts ("Q8") and
        interactive routes ("net:GND") the user lets move / holds still --
        with anything in ``move`` only those may move. ``partial``: when it
        can't get all the way, "partial" is a plan that gets as far as it
        can (commit it to route part way). Returns the plan ("pushed": the
        nets it moves):
        "ok", "net", "a", "b", "mode", "preview" (what would be drawn, world
        DBU), "summary" (length, bends, vias, crossovers, jumpers), "cost",
        "reason" (why not, when it failed), "time_s"."""
        return _ir.plan(self, at=at, sli=sli, net=net, mode=mode, cell_name=cell_name,
                        on_line=on_line, cancel=cancel, collide=collide, width=width,
                        avoid=avoid, waypoints=waypoints, move=move, fix=fix, partial=partial)

    def iroute_commit(self, plan: dict) -> dict:
        """Draw an iroute_plan() result (one undo step) and lock it, so
        Autoroute and Unroute leave it alone."""
        return _ir.commit(self, plan)

    def iroute(self, at=None, sli=None, net: Optional[str] = None, mode: str = "auto",
               cell_name: Optional[str] = None, on_line=None, cancel=None,
               collide: str = "nudge", width=None, waypoints=None, move=None, fix=None,
               partial: bool = False) -> dict:
        """iroute_plan() and, when it routed, iroute_commit(): the plan plus
        "drawn" (None when nothing was drawn). ``partial``: draw part way
        when it can't get all the way ("part_way": True)."""
        return _ir.route(self, at=at, sli=sli, net=net, mode=mode, cell_name=cell_name,
                         on_line=on_line, cancel=cancel, collide=collide, width=width,
                         waypoints=waypoints, move=move, fix=fix, partial=partial)

    def iroute_count(self, cell_name: Optional[str] = None) -> dict:
        """SLIs left: {"total", "nets", "by_net": {net: n}}."""
        return _ir.count(self, cell_name=cell_name)

    def iroute_ripup(self, at, cell_name: Optional[str] = None, tol: Optional[float] = None) -> dict:
        """Rip up the one connection under the point ``at`` (one undo step):
        a whole interactive route, or any other track from there to the
        nearest pad or T-junction each way. The SLI comes back."""
        return _ir.ripup(self, at, cell_name=cell_name, tol=tol)

    def iroute_locked(self, cell_name: Optional[str] = None) -> int:
        """How many shapes of locked interactive routes the cell has."""
        return len(_ir.live_locked(self, cell_name or self.current_cell_name))

    def iroute_release(self, cell_name: Optional[str] = None) -> int:
        """Unlock every interactive route in the cell (one undo step)."""
        return _ir.release(self, cell_name=cell_name)

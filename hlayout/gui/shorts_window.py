# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Edit > Shorts... -- every place a short circuit's nets meet, one row each.

A short (copper joining two or more named nets, Session.find_shorts())
can touch in several places; each one is a row: the short's number, the
nets that meet there, how (copper touching, a contact through the
dielectric, a bond landing ...) and where. Picking one -- click,
Up/Down, or Prev/Next -- Zoom Windows round that spot, with the short
drawn in red (Edit > Highlight Shorts is turned on). Refresh re-reads
the list after an edit. The SHORTS command steps through the same list
(SHORTS NEXT / PREV / <n>).
"""

import tkinter as tk
from tkinter import ttk

#: half-size (um) of the area a short's spot is zoomed to
SHORT_ZOOM_UM = 1500.0

_HOW = {"touch": "copper touching", "via": "contact through the dielectric",
        "pin": "on a pad / bond landing", "jumper": "wire-bond jumper"}


def short_points(shorts) -> list:
    """Every meeting point of ``shorts`` (find_shorts() / shorts_overlay()
    result), in order: [{"short", "shorts", "point", "points", "nets",
    "all_nets", "at", "how"}] -- ``short``/``point`` 1-based. A short with
    no meeting point listed gets one row with ``at`` None."""
    out = []
    n = len(shorts or [])
    for i, x in enumerate(shorts or [], 1):
        where = [w for w in (x.get("where") or []) if w.get("at")]
        if where:
            spots = [(tuple(w["at"]), list(w.get("nets") or x["nets"]), w.get("how") or "")
                     for w in where]
        elif x.get("at"):
            spots = [(tuple(a), list(x["nets"]), "") for a in x["at"]]
        else:
            spots = [(None, list(x["nets"]), "")]
        for j, (at, nets, how) in enumerate(spots, 1):
            out.append({"short": i, "shorts": n, "point": j, "points": len(spots),
                        "nets": nets, "all_nets": list(x["nets"]), "at": at,
                        "how": _HOW.get(how, how)})
    return out


def point_text(p) -> str:
    at = (f" at ({p['at'][0] / 1000:.2f}, {p['at'][1] / 1000:.2f}) mm"
          if p.get("at") else "")
    how = f" ({p['how']})" if p.get("how") else ""
    return (f"short {p['short']} of {p['shorts']}, spot {p['point']} of {p['points']}: "
            f"{' + '.join(p['nets'])}{at}{how}")


def goto_point(view, p, pieces=None):
    """Zoom ``view`` (the LayoutCanvas) round the spot ``p``; a spot with
    no position zooms to the short's copper ``pieces`` instead."""
    if view is None:
        return
    if p.get("at"):
        cx, cy = p["at"]
        h = SHORT_ZOOM_UM
        view.zoom_to_window(cx - h, cy - h, cx + h, cy + h)
    elif pieces:
        from shapely.ops import unary_union
        view.zoom_to_window(*unary_union([g for _l, g in pieces]).bounds)


class ShortsWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Shorts")
        self.geometry("520x380")
        self.resizable(True, True)
        self.points = []
        self.overlay = []
        self.head_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="")
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self.bind("<F5>", lambda e: self.refresh())
        self.refresh()

    def _build(self):
        frm = ttk.Frame(self, padding=6)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, textvariable=self.head_var, font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, columnspan=5, sticky="w", pady=(0, 4))
        cols = ("short", "nets", "how", "at")
        self.tree = ttk.Treeview(frm, columns=cols, show="headings", selectmode="browse", height=12)
        for c, w, txt in (("short", 60, "Short"), ("nets", 220, "Nets meeting"),
                          ("how", 120, "How"), ("at", 110, "At (mm)")):
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w")
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, columnspan=4, sticky="nsew")
        sb.grid(row=1, column=4, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        ttk.Button(frm, text="< Prev", command=lambda: self.step(-1)).grid(
            row=2, column=0, sticky="ew", pady=4)
        ttk.Button(frm, text="Next >", command=lambda: self.step(1)).grid(
            row=2, column=1, sticky="ew", pady=4)
        ttk.Button(frm, text="Refresh", command=self.refresh).grid(
            row=2, column=2, sticky="ew", pady=4)
        ttk.Button(frm, text="Close", command=self.close).grid(
            row=2, column=3, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frm, textvariable=self.status_var, foreground="#555", wraplength=500).grid(
            row=3, column=0, columnspan=5, sticky="w")
        frm.rowconfigure(1, weight=1)
        for c in range(4):
            frm.columnconfigure(c, weight=1)

    def refresh(self):
        s = self.app.session
        name = s.current_cell_name
        try:
            self.overlay = s.shorts_overlay(cell_name=name) if name else []
        except Exception as exc:
            self.overlay = []
            self.status_var.set(f"shorts: {exc}")
        self.points = short_points(self.overlay)
        n = len(self.overlay)
        self.head_var.set(f"{n} short{'' if n == 1 else 's'}, {len(self.points)} "
                          f"place{'' if len(self.points) == 1 else 's'} where nets meet"
                          if n else "No shorts: no copper joins two named nets")
        self.tree.delete(*self.tree.get_children())
        for i, p in enumerate(self.points):
            at = f"{p['at'][0] / 1000:.2f}, {p['at'][1] / 1000:.2f}" if p["at"] else ""
            self.tree.insert("", "end", iid=str(i),
                             values=(f"{p['short']}.{p['point']}", " + ".join(p["nets"]),
                                     p["how"], at))
        if n:
            self.status_var.set("Pick one to go to it.")
        return self.points

    def select(self, index):
        if not 0 <= index < len(self.points):
            return None
        iid = str(index)
        if tuple(self.tree.selection()) != (iid,):
            self._quiet = True
            self.tree.selection_set(iid)
            self.tree.see(iid)
        return self._show(index)

    def step(self, delta):
        if not self.points:
            return None
        cur = self.tree.selection()
        i = (int(cur[0]) + delta) if cur else (0 if delta > 0 else -1)
        return self.select(i % len(self.points))

    def _on_select(self):
        if getattr(self, "_quiet", False):
            self._quiet = False
            return
        cur = self.tree.selection()
        if cur:
            self._show(int(cur[0]))

    def _show(self, index):
        p = self.points[index]
        app = self.app
        if not getattr(app, "highlight_shorts", True):
            app.highlight_shorts = True
            var = getattr(app, "highlight_shorts_var", None)
            if var is not None:
                var.set(True)
            app._shorts_sig = None
            app.refresh_all()
        pieces = self.overlay[p["short"] - 1].get("pieces") if self.overlay else None
        goto_point(app.canvas, p, pieces)
        app.canvas.short_cursor = index
        text = point_text(p)
        self.status_var.set(text)
        try:
            app.status.set(text)
        except Exception:
            pass
        return p

    def close(self):
        self.app._shorts_window = None
        self.destroy()


def open_shorts_window(app):
    """Edit > Shorts... . One window per App: calling again refreshes it."""
    win = getattr(app, "_shorts_window", None)
    if win is not None and win.winfo_exists():
        win.refresh()
        win.lift()
        win.focus_set()
        return win
    win = ShortsWindow(app)
    app._shorts_window = win
    return win

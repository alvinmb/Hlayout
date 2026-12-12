# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tools > Count SLIs -- every SLI left to route, one row each.

The count (SLIs and nets) heads the window; the list below has one row
per straight-line interconnect, SHORTEST FIRST, so the short gaps that
are hard to spot on a busy board come to the top. Picking one -- click,
Up/Down, or Prev/Next -- picks out that SLI on the canvas (thick, both
ends ringed) and Zoom Windows round it. Click a column heading to sort
by it. Refresh re-reads the list after routing.
"""

import math
import tkinter as tk
from tkinter import ttk


def sli_rows(data) -> list:
    """[{"net", "seg": (x0, y0, x1, y1), "length"}] from the canvas SLI
    data, shortest first -- no-connect nets (~..., unconnected-...) left out,
    as Autoroute and IROUTE COUNT leave them out."""
    out = []
    for n in data.get("nets", []) or []:
        net = str(n.get("net") or "")
        if not net or net.startswith("~") or net.lower().startswith("unconnected"):
            continue
        for s in n.get("segments") or []:
            x0, y0, x1, y1 = (float(v) for v in s)
            out.append({"net": net, "seg": (x0, y0, x1, y1),
                        "length": math.hypot(x1 - x0, y1 - y0)})
    out.sort(key=lambda r: (r["length"], r["net"]))
    return out


class SliCountWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Count SLIs")
        self.geometry("400x460")
        self.resizable(True, True)
        self.rows = []
        self._sort = ("length", False)
        self.zoom_var = tk.BooleanVar(value=True)
        self.only_var = tk.BooleanVar(value=False)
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
        cols = ("n", "net", "length")
        self.tree = ttk.Treeview(frm, columns=cols, show="headings", selectmode="browse", height=14)
        for c, w, txt in (("n", 40, "#"), ("net", 190, "Net"), ("length", 90, "SLI (mm)")):
            self.tree.heading(c, text=txt, command=lambda c=c: self.sort_by(c))
            self.tree.column(c, width=w, anchor="w" if c == "net" else "e")
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, columnspan=4, sticky="nsew")
        sb.grid(row=1, column=4, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.tree.bind("<Double-1>", lambda e: self._on_select(force_zoom=True))
        ttk.Checkbutton(frm, text="Zoom to SLI", variable=self.zoom_var).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Checkbutton(frm, text="Show this net only", variable=self.only_var,
                        command=self._on_only).grid(row=2, column=2, columnspan=3, sticky="w",
                                                    pady=(6, 0))
        ttk.Button(frm, text="< Prev", command=lambda: self.step(-1)).grid(
            row=3, column=0, sticky="ew", pady=4)
        ttk.Button(frm, text="Next >", command=lambda: self.step(1)).grid(
            row=3, column=1, sticky="ew", pady=4)
        ttk.Button(frm, text="Refresh", command=self.refresh).grid(
            row=3, column=2, sticky="ew", pady=4)
        ttk.Button(frm, text="Close", command=self.close).grid(
            row=3, column=3, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frm, textvariable=self.status_var, foreground="#555", wraplength=380).grid(
            row=4, column=0, columnspan=5, sticky="w")
        frm.rowconfigure(1, weight=1)
        for c in range(4):
            frm.columnconfigure(c, weight=1)

    # --- data ----------------------------------------------------------------
    def refresh(self):
        cv = self.app.canvas
        keep = (cv.sli_focus, cv.sli_focus_seg)
        try:
            data = cv.sli_unrouted()
        except Exception as exc:          # no net names, no cell ...
            data = {"nets": []}
            self.status_var.set(f"no SLI: {exc}")
        self.rows = sli_rows(data)
        nets = len({r["net"] for r in self.rows})
        total = len(self.rows)
        self.head_var.set(f"{total} SLI{'' if total == 1 else 's'} left to route, "
                          f"on {nets} net{'' if nets == 1 else 's'}")
        try:
            self.app.status.set(self.head_var.get())
        except Exception:
            pass
        self._fill()
        if total:
            self.status_var.set("Shortest first -- pick one to go to it.")
        else:
            self.status_var.set("Nothing left to route.")
        # keep the picked SLI picked, if it is still there
        if keep[0] is not None and keep[1] is not None:
            for i, r in enumerate(self.rows):
                if r["net"] == keep[0] and cv._same_sli(keep[1], r["seg"]):
                    self._quiet = True
                    self.tree.selection_set(str(i))
                    self.tree.see(str(i))
                    break
        return self.rows

    def _order(self):
        key, rev = self._sort
        idx = list(range(len(self.rows)))
        if key == "net":
            idx.sort(key=lambda i: (self.rows[i]["net"], self.rows[i]["length"]), reverse=rev)
        elif key == "length":
            idx.sort(key=lambda i: (self.rows[i]["length"], self.rows[i]["net"]), reverse=rev)
        else:
            idx.sort(reverse=rev)
        return idx

    def _fill(self):
        self.tree.delete(*self.tree.get_children())
        for i in self._order():
            r = self.rows[i]
            self.tree.insert("", "end", iid=str(i),
                             values=(i + 1, r["net"], f"{r['length'] / 1000:.3f}"))

    def sort_by(self, col):
        key = {"n": "n", "net": "net", "length": "length"}[col]
        rev = (not self._sort[1]) if self._sort[0] == key else False
        self._sort = (key, rev)
        sel = self.tree.selection()
        self._fill()
        if sel:
            self._quiet = True
            self.tree.selection_set(sel[0])
            self.tree.see(sel[0])

    def select(self, index, zoom=None):
        """Pick row ``index`` (0 = shortest). Returns its row."""
        if not 0 <= index < len(self.rows):
            return None
        iid = str(index)
        if tuple(self.tree.selection()) != (iid,):
            self._quiet = True
            self.tree.selection_set(iid)
            self.tree.see(iid)
        return self._show(index, self.zoom_var.get() if zoom is None else zoom)

    def step(self, delta):
        order = [int(i) for i in self.tree.get_children()]
        if not order:
            return None
        cur = self.tree.selection()
        if cur and int(cur[0]) in order:
            pos = (order.index(int(cur[0])) + delta) % len(order)
        else:
            pos = 0 if delta > 0 else len(order) - 1
        return self.select(order[pos])

    def _on_select(self, force_zoom=False):
        if getattr(self, "_quiet", False):
            self._quiet = False
            return
        cur = self.tree.selection()
        if cur:
            self._show(int(cur[0]), True if force_zoom else self.zoom_var.get())

    def _show(self, index, zoom):
        r = self.rows[index]
        cv = self.app.canvas
        cv.sli_focus_only = bool(self.only_var.get())
        if hasattr(self.app, "show_sli_var"):
            self.app.show_sli_var.set(True)
        cv.focus_sli(r["net"], r["seg"], zoom=zoom)
        x0, y0, x1, y1 = r["seg"]
        msg = (f"SLI {index + 1}: {r['net']}, {r['length'] / 1000:.3f} mm, "
               f"({x0 / 1000:.2f}, {y0 / 1000:.2f}) to ({x1 / 1000:.2f}, {y1 / 1000:.2f}) mm")
        self.status_var.set(msg)
        try:
            self.app.status.set(msg)
        except Exception:
            pass
        return r

    def _on_only(self):
        cv = self.app.canvas
        cv.sli_focus_only = bool(self.only_var.get())
        cv.redraw()

    def close(self):
        try:
            cv = self.app.canvas
            cv.sli_focus = None
            cv.sli_focus_seg = None
            cv.sli_focus_only = False
            cv.redraw()
        finally:
            self.app._sli_count_window = None
            self.destroy()


def open_sli_count_window(app):
    """Tools > Count SLIs. One window per App: calling again refreshes it."""
    win = getattr(app, "_sli_count_window", None)
    if win is not None and win.winfo_exists():
        win.refresh()
        win.lift()
        win.focus_set()
        return win
    win = SliCountWindow(app)
    app._sli_count_window = win
    return win

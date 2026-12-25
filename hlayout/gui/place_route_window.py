# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tools > Place and Route... -- one conductor, parts and tracks together
(hlayout.scripting.place_route). The design is read and drawn on the main
thread; the work in between runs on its own, so the window stays live.
Stop keeps the best found so far."""
import os
import threading
import tkinter as tk
from tkinter import filedialog, ttk


class PlaceRouteWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Place and Route -- one conductor, wire-bond jumpers")
        self.transient(app)
        self.minsize(720, 460)
        self._lines, self._result, self._cancel, self._busy = [], None, False, False
        self._job = self._after = None
        last = ""
        try:
            last = app.session.autoplace_settings().get("last_netlist") or ""
        except Exception:
            pass
        cpus = os.cpu_count() or 1
        self.v = {"netlist": tk.StringVar(value=last if os.path.exists(last) else ""),
                  "minutes": tk.StringVar(value="5"),
                  "workers": tk.StringVar(value=str(max(1, min(8, cpus - 1)))),
                  "seeds": tk.StringVar(value="4"), "seed": tk.StringVar(value="0"),
                  "jumper_cost": tk.StringVar(value="8")}
        self.fresh = tk.BooleanVar(value=False)
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _e: self.close())

    def _build(self):
        f = ttk.Frame(self, padding=10)
        f.pack(fill="both", expand=True)
        g = ttk.Frame(f)
        g.pack(fill="x")
        g.columnconfigure(1, weight=1)
        ttk.Label(g, text="Netlist (optional):").grid(row=0, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.v["netlist"]).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(g, text="Browse...", command=self._browse).grid(row=0, column=2)
        o = ttk.Frame(f)
        o.pack(fill="x", pady=(8, 0))
        for k, label in (("minutes", "Minutes"), ("workers", "Workers"),
                         ("seeds", "Auto Place starts"), ("seed", "Seed"),
                         ("jumper_cost", "A jumper is worth (mm of track)")):
            ttk.Label(o, text=label).pack(side="left", padx=(0, 4))
            ttk.Entry(o, textvariable=self.v[k], width=5).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(f, variable=self.fresh,
                        text="Ignore the placement on the board (start from Auto Place)"
                        ).pack(anchor="w", pady=(6, 0))
        ttk.Label(f, text="Locked parts stay where they are. Tracks on the board are replaced.",
                  ).pack(anchor="w")
        b = ttk.Frame(f)
        b.pack(fill="x", pady=8)
        self.run_btn = ttk.Button(b, text="Run", command=self.run)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(b, text="Stop (keep the best)", command=self._stop,
                                   state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(b, text="Close", command=self.close).pack(side="right")
        self.result = ttk.Label(f, text="", wraplength=680, justify="left")
        self.result.pack(side="bottom", anchor="w", pady=(6, 0))
        w = ttk.Frame(f)
        w.pack(fill="both", expand=True)
        self.log = tk.Text(w, height=14, wrap="none", state="disabled")
        sb = ttk.Scrollbar(w, command=self.log.yview)
        self.log.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _browse(self):
        p = filedialog.askopenfilename(parent=self, title="Netlist",
                                       filetypes=[("Netlists", "*.net *.csv"), ("All files", "*.*")])
        if p:
            self.v["netlist"].set(p)

    def _say(self, line):
        self.log.config(state="normal")
        self.log.insert("end", str(line) + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def _fail(self, e):
        self.result.config(text=f"Failed: {e}", foreground="#c5221f")

    def run(self):
        if self._busy:
            return
        from ..scripting import place_route as PR
        try:
            kw = {"minutes": float(self.v["minutes"].get()), "workers": int(self.v["workers"].get()),
                  "seeds": int(self.v["seeds"].get()), "seed": int(self.v["seed"].get()),
                  "jumper_cost": 1000.0 * float(self.v["jumper_cost"].get()),
                  "fresh": self.fresh.get()}
        except ValueError:
            self._fail("the settings must be numbers")
            return
        self.result.config(text="")
        self._say("reading the design ...")
        self.update_idletasks()
        try:
            self._job = PR.prepare(self.app.session, self.v["netlist"].get().strip() or None,
                                   on_line=self._say, **kw)
        except Exception as e:
            self._fail(e)
            return
        self._session = self.app.session
        self._mark = self._session.library
        self._cancel, self._result, self._lines, self._busy = False, None, [], True
        self.run_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        job = self._job

        def work():
            try:
                self._result = ("ok", PR.solve(job, on_line=self._lines.append,
                                               cancel=lambda: self._cancel))
            except BaseException as e:
                self._result = ("err", e)
        threading.Thread(target=work, daemon=True).start()
        self._poll()

    def _stop(self):
        self._cancel = True
        self._say("stopping: finishing the best so far ...")

    def _poll(self):
        while self._lines:
            self._say(self._lines.pop(0))
        if self._result is None:
            self._after = self.after(200, self._poll)
            return
        self._busy = False
        self.run_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        kind, sol = self._result
        if kind == "err":
            self._fail(sol)
            return
        from ..scripting import place_route as PR
        s = self.app.session
        if s is not self._session or s.library is not self._mark:
            self._fail("another design was opened meanwhile -- nothing drawn")
            return
        try:
            st = PR.draw(s, self._job, sol, on_line=self._say)
            shorts = s.find_shorts(cell_name=self._job["name"])
        except Exception as e:
            self._fail(e)
            return
        self.app.refresh_all()
        rs, p = st["stats"], st["place"]
        txt = (f"Routed {rs['routed']} of {rs['connections']} connections: {st['jumpers']} jumper(s), "
               f"{rs['traceLengthUm'] / 1000:.0f} mm of track; {len(p['moved'])} part(s) moved.")
        if st["unrouted"]:
            txt += "\nOpen: " + "; ".join(f"{u['net']} {u['from']} - {u['to']}" for u in st["unrouted"])
        if p["illegal"]:
            txt += "\nToo close together: " + ", ".join(" / ".join(map(str, v[:-1])) for v in p["illegal"])
        if shorts:
            txt += "\nSHORT CIRCUITS: " + "; ".join(" + ".join(x["nets"]) for x in shorts)
        bad = shorts or p["illegal"]
        self.result.config(text=txt, foreground="#c5221f" if bad else
                           ("#d56e00" if st["unrouted"] else "#1e8e3e"))

    def close(self):
        self._cancel = True
        if self._after is not None:
            try:
                self.after_cancel(self._after)
            except tk.TclError:
                pass
        self.destroy()


def open_place_route_window(app):
    w = getattr(app, "_place_route_window", None)
    if w is not None and w.winfo_exists():
        w.lift()
        return w
    app._place_route_window = PlaceRouteWindow(app)
    return app._place_route_window

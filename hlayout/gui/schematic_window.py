# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tools > Schematic Placement... -- the KiCad schematic beside the layout.

The schematic (the .kicad_sch beside the netlist Read Netlist last read)
is drawn read-only, one tab per sheet, each symbol coloured by its state
in the layout:

    unplaced     KiCad colours          placed       green
    wrong cell   orange                 can't place  grey, red cross
    header (J1)  grey -- the package, never placed from here
    selected     yellow halo, in both windows

Click an unplaced symbol: the part is placed near the parts it connects to
(the centroid of their pins and of its header pins' I/O pads, nearest free
spot) and selected in the layout, ready to move. With nothing of it placed
yet it hangs on the layout cursor instead. Printed resistors are built from
their Resistor Designer design (or sized from the value). One undo step
each. Click a placed symbol: the layout selects and zooms to it.
Shift+click: pick it up again. N (or Next Unplaced): the unplaced part with
most connections to what is placed. Drag a box: place every unplaced part
in it. Picking a part in the layout picks its symbol here.

Wheel zooms about the cursor, middle or right drag pans, Home fits.
"""

import math
import os
import tkinter as tk
from tkinter import filedialog, ttk

from ..core.errors import LayoutError
from ..io import kicad_sch as ks
from ..scripting import schematic_place as sp

BG = "#f5f4ef"
WIRE = "#008400"
JUNCTION = "#008400"
LABEL = "#000000"
BUS = "#0000c4"
SHEET = "#840084"
BODY_FILL = "#ffffc2"

#: state -> (outline, fill tint or None, reference text colour)
STATE_STYLE = {
    sp.UNPLACED: ("#840000", None, "#006464"),
    sp.PLACED: ("#1b7a1b", "#c8f0c8", "#1b7a1b"),
    sp.WRONG: ("#d97a00", "#ffe0b0", "#d97a00"),
    sp.CANT: ("#909090", "#e6e6e6", "#909090"),
    sp.HEADER: ("#a0a0a0", None, "#a0a0a0"),
}
SELECT_HALO = "#ffd400"
LAYOUT_MARK = "#2ca02c"
LEGEND = (("Unplaced", sp.UNPLACED), ("Placed", sp.PLACED), ("Wrong cell", sp.WRONG),
          ("Can't place", sp.CANT), ("Header", sp.HEADER))
POLL_MS = 300


def _anchor(justify, angle):
    h = "w" if "left" in justify else "e" if "right" in justify else ""
    v = "n" if "top" in justify else "s" if "bottom" in justify else ""
    if int(round(angle)) % 180 == 90:       # turned text: KiCad's left is the bottom
        h, v = {"w": "s", "e": "n", "": ""}[h], {"n": "w", "s": "e", "": ""}[v]
        return (v + h) if (v + h) in ("ne", "nw", "se", "sw") else (h or v or "center")
    a = v + h
    return a if a else "center"


class SchematicWindow(tk.Toplevel):
    def __init__(self, app, sch_path=None, netlist_path=None, tile=True):
        super().__init__(app)
        self.app = app
        self.title("Schematic Placement")
        self.geometry("760x620")
        self.sch = None
        self.sch_path = None
        self.sch_mtime = None
        self.netlist = None
        self.netlist_path = None
        self.parts = {}
        self.states = {}
        self.selected_ref = None
        self.placed_here = set()          # placed from this window, this session
        self.views = []                   # one per sheet tab
        self._sig = None
        self._sel_sig = None
        self._tip = None
        self._job = None
        self.status_var = tk.StringVar(value="")
        self.count_var = tk.StringVar(value="")
        self.mark_var = tk.BooleanVar(value=True)
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self._cancel_box())
        for k in ("n", "N"):
            self.bind(f"<KeyPress-{k}>", lambda e: self.next_unplaced())
        self.bind("<F5>", lambda e: self.reload())
        self.bind("<FocusIn>", lambda e: self._check_disk())
        self.load(sch_path, netlist_path)
        if tile:
            self.after(50, self.tile)
        self._job = self.after(POLL_MS, self._poll)

    # --- layout ------------------------------------------------------------------
    def _build(self):
        bar = ttk.Frame(self, padding=(6, 4))
        bar.pack(fill="x")
        ttk.Button(bar, text="Next Unplaced (N)", command=self.next_unplaced).pack(side="left")
        ttk.Button(bar, text="Fit", command=lambda: self.view and self.view.fit()).pack(
            side="left", padx=(6, 0))
        ttk.Button(bar, text="Tile", command=self.tile).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Reload", command=self.reload).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(bar, text="Mark placed on layout", variable=self.mark_var,
                        command=self._update_layout_marks).pack(side="left", padx=(10, 0))
        leg = ttk.Frame(self, padding=(6, 0))
        leg.pack(fill="x")
        for text, st in LEGEND:
            out, fill, _t = STATE_STYLE[st]
            c = tk.Canvas(leg, width=14, height=14, highlightthickness=0, bg=BG)
            c.create_rectangle(2, 2, 12, 12, outline=out, fill=fill or BODY_FILL, width=2)
            if st == sp.CANT:
                c.create_line(2, 2, 12, 12, fill="#d00000", width=2)
            c.pack(side="left")
            ttk.Label(leg, text=text).pack(side="left", padx=(2, 10))
        ttk.Label(leg, textvariable=self.count_var).pack(side="right")
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=4, pady=4)
        ttk.Label(self, textvariable=self.status_var, anchor="w", relief="sunken").pack(
            fill="x", side="bottom")

    @property
    def view(self):
        if not self.views:
            return None
        try:
            return self.views[self.nb.index(self.nb.select())]
        except tk.TclError:
            return self.views[0]

    def tile(self):
        """Layout editor on the left 60 % of the screen, this on the right 40 %."""
        try:
            self.update_idletasks()
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            h = sh - 80
            lw = int(sw * 0.6)
            self.app.state("normal")
            self.app.geometry(f"{lw}x{h}+0+0")
            self.geometry(f"{sw - lw - 16}x{h}+{lw + 8}+0")
            self.after(100, lambda: self.view and self.view.fit())
        except tk.TclError:
            pass

    # --- loading -------------------------------------------------------------------
    def _paths(self, sch_path, netlist_path):
        from ..scripting.autoplace_session import load_settings
        from ..scripting.schematic_check import netlist_path as _np
        lib = self.app.session.library
        npath = _np(lib, netlist_path)
        if sch_path:
            return sch_path, npath
        saved = (load_settings(lib) or {}).get("schematic_path") or ""
        if saved and os.path.isfile(saved):
            return saved, npath
        p = ks.schematic_for_netlist(npath)
        if p:
            return p, npath
        p = filedialog.askopenfilename(
            parent=self, title="Schematic for this netlist",
            initialdir=os.path.dirname(npath),
            filetypes=[("KiCad schematic", "*.kicad_sch"), ("All files", "*.*")])
        if not p:
            raise LayoutError("no schematic chosen")
        try:
            from ..scripting.autoplace_session import save_settings
            save_settings(lib, {"schematic_path": p})
        except Exception:
            pass
        return p, npath

    def load(self, sch_path=None, netlist_path=None):
        try:
            sch_path, npath = self._paths(sch_path, netlist_path)
            self.sch = ks.load(sch_path)
            self.netlist, self.netlist_path = sp.load_netlist(self.app.session, npath)
            self.parts = sp.parts(self.app.session, self.netlist, self.netlist_path)
        except (LayoutError, OSError, ValueError) as e:
            self.status_var.set(str(e))
            self.sch = self.sch or ks.Schematic()
            self.parts = self.parts or {}
        else:
            self.sch_path = sch_path
            try:
                self.sch_mtime = os.path.getmtime(sch_path)
            except OSError:
                self.sch_mtime = None
            self.title(f"Schematic Placement - {os.path.basename(sch_path)}")
        cur = self.nb.index(self.nb.select()) if self.views else 0
        for v in self.views:
            v.frame.destroy()
        self.views = []
        for name, sheet in self.sch.all_sheets():
            v = SheetView(self, sheet, name)
            self.nb.add(v.frame, text=name)
            self.views.append(v)
        if self.views:
            self.nb.select(min(cur, len(self.views) - 1))
        self._sig = None
        self.refresh_states(force=True)
        self.after(60, lambda: [v.fit() for v in self.views])

    def reload(self):
        self.load(self.sch_path, self.netlist_path)
        self.status_var.set("reloaded")

    def _check_disk(self):
        if not self.sch_path or self.sch_mtime is None:
            return
        try:
            m = os.path.getmtime(self.sch_path)
        except OSError:
            return
        if m != self.sch_mtime:
            self.reload()
            self.status_var.set("the schematic changed on disk -- reloaded")

    # --- state -------------------------------------------------------------------------
    def _layout_sig(self):
        s = self.app.session
        cell = s.library.cells.get(s.current_cell_name)
        if cell is None:
            return None
        return (s.current_cell_name, id(cell),
                tuple(sorted((r.label, r.cell_name) for r in cell.srefs if r.label)))

    def refresh_states(self, force=False):
        sig = self._layout_sig()
        if not force and sig == self._sig:
            return False
        self._sig = sig
        try:
            self.states = sp.states(self.app.session, self.parts)
        except Exception:
            self.states = {}
        n_place = sum(1 for st in self.states.values() if st != sp.HEADER)
        done = sum(1 for st in self.states.values() if st in (sp.PLACED, sp.WRONG))
        cant = sum(1 for st in self.states.values() if st == sp.CANT)
        wrong = sum(1 for st in self.states.values() if st == sp.WRONG)
        txt = f"Placed {done} / {n_place}"
        if wrong:
            txt += f" - {wrong} wrong cell"
        if cant:
            txt += f" - {cant} can't place"
        self.count_var.set(txt)
        for v in self.views:
            v.draw()
        self._update_layout_marks()
        return True

    def state_of(self, ref):
        if ref not in self.parts:
            return sp.CANT
        return self.states.get(ref, sp.UNPLACED)

    def _poll(self):
        self._job = None
        if not self.winfo_exists():
            return
        try:
            self.refresh_states()
            self._follow_layout_selection()
        except tk.TclError:
            return
        except Exception:
            pass
        self._job = self.after(POLL_MS, self._poll)

    def _follow_layout_selection(self):
        sel = getattr(self.app.canvas, "selected", None)
        ref = None
        if sel and sel[0] == "sref":
            ref = getattr(sel[1], "label", None) or None
        if ref == self._sel_sig:
            return
        self._sel_sig = ref
        if ref and ref in self.parts and ref != self.selected_ref:
            self.select(ref, cross_probe=False)

    def _update_layout_marks(self):
        cv = self.app.canvas
        marks = {r: LAYOUT_MARK for r in self.placed_here
                 if self.states.get(r) in (sp.PLACED, sp.WRONG)} if self.mark_var.get() else {}
        if getattr(cv, "ref_marks", None) != marks:
            cv.ref_marks = marks
            try:
                cv.redraw()
            except tk.TclError:
                pass

    # --- selection and placing ------------------------------------------------------
    def select(self, ref, cross_probe=True, pan=True):
        """Pick ``ref``'s symbol (switching sheet), and with ``cross_probe``
        its part in the layout."""
        self.selected_ref = ref
        for i, v in enumerate(self.views):
            if any(s.ref == ref for s in v.sheet.symbols):
                if self.nb.index(self.nb.select()) != i:
                    self.nb.select(i)
                if pan:
                    v.show(ref)
        for v in self.views:
            v.draw()
        if cross_probe and ref in sp.placed_instances(self.app.session):
            self._sel_sig = ref
            self.app.canvas.focus_ref(ref)

    def click(self, ref, shift=False):
        if ref is None:
            return
        st = self.state_of(ref)
        p = self.parts.get(ref)
        if st in (sp.PLACED, sp.WRONG):
            self.select(ref)
            if shift:
                self.pick_up(ref)
            else:
                cellname = sp.placed_instances(self.app.session)[ref].cell_name
                msg = f"{ref}: placed ({cellname})"
                if st == sp.WRONG:
                    msg += f" -- the cell map gives {p.cell}"
                self.status_var.set(msg)
            return
        self.select(ref, cross_probe=False)
        if st == sp.HEADER:
            self.status_var.set(f"{ref} is the module's header / package -- not placed from "
                                "the schematic")
            return
        if st == sp.CANT:
            self.status_var.set(f"{ref}: {p.reason if p else 'not in the netlist -- export it again'}")
            return
        self.place(ref)

    def place(self, ref, carry_if_alone=True):
        """Place one unplaced part. Returns the sref or None."""
        s = self.app.session
        cv = self.app.canvas
        try:
            r = sp.place_near(s, ref, self.netlist, self.parts, grid=self._grid())
            alone = r is None
            if alone:
                at = self._view_centre()
                r = sp.place_near(s, ref, self.netlist, self.parts, at=at, grid=self._grid())
        except sp.NoSpotError as e:
            return self._carry_new(ref, e) if carry_if_alone else self._fail(e)
        except LayoutError as e:
            return self._fail(e)
        self.app.refresh_all()
        watch = getattr(self.app, "_watch_shorts", None)
        if watch is not None:
            try:
                watch()                 # the short guard now, not after idle
            except Exception:
                pass
        if ref not in sp.placed_instances(s):
            # the short guard took it back (App._block_new_shorts): there was
            # no short-free spot near its connections
            self.refresh_states(force=True)
            self.status_var.set(f"{ref}: no short-free spot found near its connections -- "
                                "place it by hand (Library Cells & Place) or make room")
            return None
        self.placed_here.add(ref)
        self.refresh_states(force=True)
        self.select(ref, cross_probe=False)
        if alone and carry_if_alone:
            def done(rr):
                self.app.refresh_all()
                self.refresh_states(force=True)
                self.status_var.set(f"{ref} placed")

            def cancel(rr):
                s.undo()
                self.placed_here.discard(ref)
                cv.selected = None
                self.app.refresh_all()
                self.refresh_states(force=True)
                self.status_var.set(f"placement of {ref} cancelled")
            cv.start_carry(r, on_done=done, on_cancel=cancel)
            self.status_var.set(f"{ref}: nothing it connects to is placed yet -- it is on the "
                                "layout cursor; click to drop, R rotates, M mirrors, Esc cancels")
        else:
            self._sel_sig = ref
            cv.focus_ref(ref)
            self.status_var.set(f"{ref} placed near its connections ({r.cell_name}) -- move it "
                                "into place in the layout")
        return r

    def _fail(self, e):
        self.status_var.set(str(e))
        return None

    def _carry_new(self, ref, why):
        """No short-free spot near: hang the part on the layout cursor
        (Library Cells & Place's carry) to drop by hand -- the short guard
        still takes back a drop that shorts."""
        p = self.parts.get(ref)
        cellname = p.cell if p is not None and p.kind == "cell" else (
            ref if p is not None and p.kind == "resistor"
            and ref in self.app.session.library.cells else None)
        if cellname is None:
            return self._fail(why)
        if p.kind == "cell":
            from ..scripting.autoplace_session import use_cell
            try:
                cellname = use_cell(self.app.session, cellname)
            except LayoutError as e:
                return self._fail(e)
        r = self.app.place_interactive(cellname, label=ref)
        self.placed_here.add(ref)
        self.refresh_states(force=True)
        self.status_var.set(f"{ref}: no short-free spot near its connections -- it is on the "
                            "layout cursor: drop it where it fits (R rotates, Esc cancels)")
        return r

    def pick_up(self, ref):
        s = self.app.session
        cv = self.app.canvas
        r = sp.placed_instances(s).get(ref)
        if r is None:
            return
        s.checkpoint()
        old = (r.origin, r.rotation, r.x_reflection)

        def done(rr):
            self.app.refresh_all()
            self.refresh_states(force=True)
            self.status_var.set(f"{ref} moved")

        def cancel(rr):
            r.origin, r.rotation, r.x_reflection = old
            try:
                s.undo()
            except Exception:
                pass
            self.app.refresh_all()
            self.status_var.set(f"move of {ref} cancelled")
        cv.start_carry(r, on_done=done, on_cancel=cancel)
        self.status_var.set(f"{ref} on the layout cursor: click to drop, Esc cancels")

    def next_unplaced(self):
        ref = sp.next_unplaced(self.app.session, self.netlist, self.parts, self.states) \
            if self.netlist is not None else None
        if ref is None:
            self.status_var.set("every part that can be placed is placed")
            return None
        self.click(ref)
        return ref

    def place_many(self, refs):
        refs = [r for r in refs if self.state_of(r) == sp.UNPLACED]
        done = []
        while refs:
            # the best connected first, so the next ones find it placed
            best = sp.next_unplaced(self.app.session, self.netlist,
                                    {r: self.parts[r] for r in refs}, self.states)
            ref = best or refs[0]
            refs.remove(ref)
            if self.place(ref, carry_if_alone=False) is not None:
                done.append(ref)
        if done:
            self.status_var.set(f"placed {len(done)}: {', '.join(done)}")
        return done

    def _grid(self):
        cv = self.app.canvas
        g = getattr(cv, "snap_dbu", 0) if getattr(cv, "snap_enabled", False) else 0
        return int(g) if g and g > 0 else 10

    def _view_centre(self):
        cv = self.app.canvas
        m = getattr(cv, "_last_mouse_dbu", None)
        if m is not None:
            return m
        try:
            return cv.to_dbu(cv.winfo_width() / 2.0, cv.winfo_height() / 2.0)
        except Exception:
            return (0, 0)

    def _cancel_box(self):
        v = self.view
        if v is not None:
            v.cancel_box()

    def close(self):
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
        try:
            self.app.canvas.ref_marks = {}
            self.app.canvas.redraw()
        except Exception:
            pass
        self.app._schematic_window = None
        self.destroy()


class SheetView:
    """One sheet drawn on a Tk canvas: zoom, pan, pick."""

    def __init__(self, win, sheet, name):
        self.win = win
        self.sheet = sheet
        self.name = name
        self.frame = ttk.Frame(win.nb)
        self.cv = tk.Canvas(self.frame, bg=BG, highlightthickness=0)
        self.cv.pack(fill="both", expand=True)
        self.z = 4.0                  # px per mm
        self.ox, self.oy = 0.0, 0.0   # sheet mm at the canvas origin
        self._pan = None
        self._box = None
        self._down = None
        cv = self.cv
        cv.bind("<Configure>", lambda e: self.draw())
        cv.bind("<MouseWheel>", self._wheel)
        cv.bind("<Button-4>", lambda e: self._zoom_at(e.x, e.y, 1.25))
        cv.bind("<Button-5>", lambda e: self._zoom_at(e.x, e.y, 0.8))
        for b in ("2", "3"):
            cv.bind(f"<ButtonPress-{b}>", self._pan_start)
            cv.bind(f"<B{b}-Motion>", self._pan_move)
        cv.bind("<ButtonPress-1>", self._press)
        cv.bind("<B1-Motion>", self._drag)
        cv.bind("<ButtonRelease-1>", self._release)
        cv.bind("<Motion>", self._hover)
        cv.bind("<Leave>", lambda e: self._hide_tip())
        cv.bind("<Home>", lambda e: self.fit())
        cv.bind("<Enter>", lambda e: cv.focus_set())

    # coordinates
    def px(self, x, y):
        return ((x - self.ox) * self.z, (y - self.oy) * self.z)

    def mm(self, X, Y):
        return (X / self.z + self.ox, Y / self.z + self.oy)

    def fit(self):
        w, h = max(self.cv.winfo_width(), 50), max(self.cv.winfo_height(), 50)
        x0, y0, x1, y1 = self.sheet.extent()
        pad = 5.0
        x0, y0, x1, y1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
        self.z = max(0.2, min(w / max(x1 - x0, 1.0), h / max(y1 - y0, 1.0)))
        self.ox = (x0 + x1) / 2.0 - w / 2.0 / self.z
        self.oy = (y0 + y1) / 2.0 - h / 2.0 / self.z
        self.draw()

    def show(self, ref):
        """Pan so ``ref`` is in view (no zoom change unless it is off-screen)."""
        sym = next((s for s in self.sheet.symbols if s.ref == ref), None)
        if sym is None:
            return
        b = self.sheet.symbol_bbox(sym)
        w, h = self.cv.winfo_width(), self.cv.winfo_height()
        X0, Y0 = self.px(b[0], b[1])
        X1, Y1 = self.px(b[2], b[3])
        if X0 < 0 or Y0 < 0 or X1 > w or Y1 > h:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            self.ox = cx - w / 2.0 / self.z
            self.oy = cy - h / 2.0 / self.z

    def _wheel(self, e):
        self._zoom_at(e.x, e.y, 1.25 if e.delta > 0 else 0.8)

    def _zoom_at(self, X, Y, f):
        x, y = self.mm(X, Y)
        self.z = min(200.0, max(0.2, self.z * f))
        self.ox, self.oy = x - X / self.z, y - Y / self.z
        self.draw()

    def _pan_start(self, e):
        self._pan = (e.x, e.y, self.ox, self.oy)

    def _pan_move(self, e):
        if self._pan is None:
            return
        x, y, ox, oy = self._pan
        self.ox, self.oy = ox - (e.x - x) / self.z, oy - (e.y - y) / self.z
        self.draw()

    # picking
    def symbol_at(self, X, Y):
        x, y = self.mm(X, Y)
        tol = 4.0 / self.z
        best = None
        for s in self.sheet.symbols:
            if s.is_power:
                continue
            b = self.sheet.symbol_bbox(s)
            if b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol:
                a = (b[2] - b[0]) * (b[3] - b[1])
                if best is None or a < best[0]:
                    best = (a, s)
            else:
                for f in s.fields:
                    if f.name == "Reference" and not f.hidden and \
                            math.hypot(f.x - x, f.y - y) < 2.0 + tol:
                        best = best or (1e9, s)
        return best[1] if best else None

    def _press(self, e):
        self.cv.focus_set()
        self._down = (e.x, e.y, bool(e.state & 0x0001))
        self._box = None

    def _drag(self, e):
        if self._down is None:
            return
        x, y, _sh = self._down
        if self._box is None and math.hypot(e.x - x, e.y - y) < 6:
            return
        if self._box is None:
            self._box = self.cv.create_rectangle(x, y, e.x, e.y, outline="#1e6fff", dash=(4, 2))
        else:
            self.cv.coords(self._box, x, y, e.x, e.y)

    def _release(self, e):
        if self._down is None:
            return
        x, y, shift = self._down
        self._down = None
        if self._box is not None:
            self.cv.delete(self._box)
            self._box = None
            a = self.mm(min(x, e.x), min(y, e.y))
            b = self.mm(max(x, e.x), max(y, e.y))
            refs = []
            for s in self.sheet.symbols:
                bb = self.sheet.symbol_bbox(s)
                if a[0] <= bb[0] and a[1] <= bb[1] and bb[2] <= b[0] and bb[3] <= b[1]:
                    refs.append(s.ref)
            self.win.place_many(refs)
            return
        sym = self.symbol_at(e.x, e.y)
        if sym is not None:
            self.win.click(sym.ref, shift=shift)

    def cancel_box(self):
        if self._box is not None:
            self.cv.delete(self._box)
        self._box = None
        self._down = None

    def _hover(self, e):
        sym = self.symbol_at(e.x, e.y)
        if sym is None:
            self._hide_tip()
            return
        p = self.win.parts.get(sym.ref)
        st = self.win.state_of(sym.ref)
        lines = [f"{sym.ref}  {sym.value}"]
        if p is not None:
            if p.kind == "resistor":
                lines.append("printed resistor")
            elif p.cell:
                lines.append(f"cell {p.cell}")
            if p.reason and st in (sp.CANT, sp.HEADER):
                lines.append(p.reason)
        if sym.footprint:
            lines.append(sym.footprint)
        lines.append({sp.UNPLACED: "unplaced - click to place", sp.PLACED: "placed - click to "
                      "find, Shift+click to move", sp.WRONG: "placed with another cell",
                      sp.CANT: "can't be placed", sp.HEADER: "header / package"}.get(st, st))
        nl = self.win.netlist
        if nl is not None:
            pins = []
            for net in nl.nets:
                for n in net.nodes:
                    if n.ref == sym.ref:
                        pins.append((n.pin, net.name.lstrip("/")))
            if pins and len(pins) <= 8:
                lines += [f"  {pn}: {nm}" for pn, nm in sorted(pins, key=lambda t: t[0])]
        text = "\n".join(lines)
        self._hide_tip()
        t = self.cv.create_text(e.x + 14, e.y + 14, text=text, anchor="nw",
                                font=("TkDefaultFont", 9), tags="tip")
        bb = self.cv.bbox(t)
        r = self.cv.create_rectangle(bb[0] - 4, bb[1] - 3, bb[2] + 4, bb[3] + 3,
                                     fill="#ffffe0", outline="#808080", tags="tip")
        self.cv.tag_lower(r, t)

    def _hide_tip(self):
        self.cv.delete("tip")

    # drawing
    def draw(self):
        cv = self.cv
        cv.delete("all")
        z = self.z
        sch = self.sheet
        for x0, y0, x1, y1 in sch.wires:
            cv.create_line(*self.px(x0, y0), *self.px(x1, y1), fill=WIRE, width=max(1, z * 0.15))
        for x0, y0, x1, y1 in sch.buses:
            cv.create_line(*self.px(x0, y0), *self.px(x1, y1), fill=BUS, width=max(2, z * 0.3))
        for pts in sch.lines:
            if len(pts) > 1:
                cv.create_line(*[c for p in pts for c in self.px(*p)], fill="#404040",
                               dash=(4, 2))
        r = max(2.0, z * 0.45)
        for x, y in sch.junctions:
            X, Y = self.px(x, y)
            cv.create_oval(X - r, Y - r, X + r, Y + r, fill=JUNCTION, outline="")
        q = max(3.0, z * 0.6)
        for x, y in sch.no_connects:
            X, Y = self.px(x, y)
            cv.create_line(X - q, Y - q, X + q, Y + q, fill="#0000c4")
            cv.create_line(X - q, Y + q, X + q, Y - q, fill="#0000c4")
        for lb in sch.labels:
            self._label(lb)
        for sb in sch.sheets:
            X0, Y0 = self.px(sb.x, sb.y)
            X1, Y1 = self.px(sb.x + sb.w, sb.y + sb.h)
            cv.create_rectangle(X0, Y0, X1, Y1, outline=SHEET, width=2)
            cv.create_text(X0, Y0 - 2, text=sb.name, anchor="sw", fill=SHEET,
                           font=("TkDefaultFont", self._fs(1.27)))
            for pin in sb.pins:
                self._label(pin)
        for s in sch.symbols:
            self._symbol(s)

    def _fs(self, size_mm):
        return -max(1, int(round(size_mm * self.z)))

    def _label(self, lb):
        if lb.size * self.z < 4:
            return
        X, Y = self.px(lb.x, lb.y)
        ang = lb.angle % 360
        col = {"global_label": "#840000", "hierarchical_label": "#840084",
               "sheet_pin": "#840084"}.get(lb.kind, LABEL)
        if lb.kind == "text":
            anchor = _anchor(lb.justify or ("left",), ang)
        else:
            anchor = {0: "w", 90: "s", 180: "e", 270: "n"}.get(int(round(ang)) % 360, "w")
            if lb.kind == "label":
                anchor = {0: "sw", 90: "se", 180: "se", 270: "sw"}.get(int(round(ang)) % 360, "sw")
        if lb.kind in ("global_label", "hierarchical_label", "sheet_pin"):
            off = lb.size * self.z * 0.8
            dx, dy = {0: (off, 0), 90: (0, -off), 180: (-off, 0), 270: (0, off)}.get(
                int(round(ang)) % 360, (off, 0))
            if lb.kind == "global_label":
                dx, dy = -dx, -dy
            X, Y = X + dx * (1 if lb.kind == "global_label" else 0), Y + dy * (
                1 if lb.kind == "global_label" else 0)
        t = self.cv.create_text(X, Y, text=lb.text, anchor=anchor, fill=col,
                                angle=90 if int(round(ang)) % 180 == 90 else 0,
                                font=("TkDefaultFont", self._fs(lb.size)))
        if lb.kind == "global_label":
            bb = self.cv.bbox(t)
            if bb:
                self.cv.create_rectangle(bb[0] - 2, bb[1] - 1, bb[2] + 2, bb[3] + 1, outline=col)

    def _symbol(self, s):
        cv = self.cv
        z = self.z
        win = self.win
        sch = self.sheet
        st = win.state_of(s.ref) if not s.is_power else sp.UNPLACED
        out, tint, ref_col = STATE_STYLE.get(st, STATE_STYLE[sp.UNPLACED])
        if s.is_power:
            out, tint, ref_col = ("#840000", None, "#840000")
        bb = sch.symbol_bbox(s)
        X0, Y0 = self.px(bb[0], bb[1])
        X1, Y1 = self.px(bb[2], bb[3])
        m = max(2.0, z * 0.6)
        if s.ref and s.ref == win.selected_ref:
            cv.create_rectangle(X0 - m * 2, Y0 - m * 2, X1 + m * 2, Y1 + m * 2,
                                fill=SELECT_HALO, outline=SELECT_HALO, width=2)
        if tint:
            cv.create_rectangle(X0 - m, Y0 - m, X1 + m, Y1 + m, fill=tint, outline="")
        width = 2 if st in (sp.PLACED, sp.WRONG) else 1
        g, pins = sch.symbol_items(s)
        lib = sch.lib_symbols.get(s.lib_id)
        for it in g:
            lw = max(width, it.width * z)
            if it.kind in ("polyline", "bezier"):
                pts = [c for p in it.pts for c in self.px(*s.to_sheet(*p))]
                if len(pts) < 4:
                    continue
                if it.fill in ("background", "outline") and len(it.pts) > 2:
                    cv.create_polygon(*pts, fill=BODY_FILL if it.fill == "background" else out,
                                      outline=out, width=lw)
                else:
                    cv.create_line(*pts, fill=out, width=lw)
            elif it.kind == "rectangle":
                (ax, ay), (bx, by) = it.pts
                pts = [c for p in ((ax, ay), (bx, ay), (bx, by), (ax, by))
                       for c in self.px(*s.to_sheet(*p))]
                fill = {"background": BODY_FILL, "outline": out}.get(it.fill, "")
                cv.create_polygon(*pts, fill=fill, outline=out, width=lw)
            elif it.kind == "circle":
                X, Y = self.px(*s.to_sheet(*it.pts[0]))
                rr = it.radius * z
                fill = {"background": BODY_FILL, "outline": out}.get(it.fill, "")
                cv.create_oval(X - rr, Y - rr, X + rr, Y + rr, outline=out, fill=fill, width=lw)
            elif it.kind == "arc":
                if len(it.pts) == 3:
                    pts = ks.arc_points(*it.pts)
                else:
                    pts = it.pts
                flat = [c for p in pts for c in self.px(*s.to_sheet(*p))]
                if len(flat) >= 4:
                    cv.create_line(*flat, fill=out, width=lw)
            elif it.kind == "text" and it.size * z >= 4:
                X, Y = self.px(*s.to_sheet(*it.pts[0]))
                cv.create_text(X, Y, text=it.text, fill=out,
                               font=("TkDefaultFont", self._fs(it.size)))
        show_nums = lib is not None and not lib.pin_numbers_hidden and z * 1.0 >= 5
        show_names = lib is not None and not lib.pin_names_hidden and z * 1.0 >= 5
        for p in pins:
            if p.hidden:
                continue
            a = math.radians(p.angle)
            ex, ey = p.x + p.length * math.cos(a), p.y + p.length * math.sin(a)
            A = self.px(*s.to_sheet(p.x, p.y))
            B = self.px(*s.to_sheet(ex, ey))
            cv.create_line(*A, *B, fill=out, width=width)
            if show_nums and p.number and p.length > 0:
                mx, my = (A[0] + B[0]) / 2.0, (A[1] + B[1]) / 2.0
                cv.create_text(mx, my - 2, text=p.number, anchor="s", fill="#a02020",
                               font=("TkDefaultFont", self._fs(1.0)))
            if show_names and p.name and p.name != "~":
                cv.create_text(*B, text=p.name, fill="#006464", anchor="center",
                               font=("TkDefaultFont", self._fs(1.0)))
        for f in s.fields:
            if f.hidden or f.name not in ("Reference", "Value") or not f.text:
                continue
            if f.size * z < 4:
                continue
            X, Y = self.px(f.x, f.y)
            ang = f.angle % 360
            if s.rot % 180 == 90:
                ang = (ang + 90) % 360
            col = ref_col if f.name == "Reference" else ("#006464" if st == sp.UNPLACED else out)
            font = ("TkDefaultFont", self._fs(f.size), "bold") if f.name == "Reference" \
                else ("TkDefaultFont", self._fs(f.size))
            cv.create_text(X, Y, text=f.text, fill=col, font=font,
                           anchor=_anchor(f.justify, 0),
                           angle=90 if int(round(f.angle)) % 180 == 90 else 0)
        if st == sp.CANT and not s.is_power:
            cv.create_line(X0, Y0, X1, Y1, fill="#d00000", width=2)
            cv.create_line(X0, Y1, X1, Y0, fill="#d00000", width=2)


def open_schematic_window(app, sch_path=None, netlist_path=None, tile=True):
    """Tools > Schematic Placement. One window per App: calling again
    brings it forward."""
    win = getattr(app, "_schematic_window", None)
    if win is not None and win.winfo_exists():
        win.deiconify()
        win.lift()
        win.focus_set()
        return win
    win = SchematicWindow(app, sch_path, netlist_path, tile=tile)
    app._schematic_window = win
    return win

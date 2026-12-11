# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Package Drawing tool -- Documentation > Package Drawing...

Drives Session.generate_package_drawing(): the package outline drawing on
the standard drawing sheet -- top view (outside size, pins and numbers,
pin-1 circle, code markings), side view (body, lid, pins) and the pin
function table. Every field starts from the design's saved package
settings and Build saves them back, so the window (and a bare PKGDRAW)
reproduce the last drawing. Pin functions are shared with the Assembly
Drawing / Pin Function Table windows.
"""

import os
import tkinter as tk
import webbrowser
from tkinter import ttk

from ..core.errors import CellError, LayoutError
from ..core.layers import NUM_LAYERS
from ..scripting.assembly import STANDARD_SCALES, _scale_text
from ..scripting.package_drawing import (find_package_cell, load_package_settings,
                                         package_pins, save_package_settings)
from .layer_util import layer_choices, layer_label

_AUTO = "Auto (largest that fits)"
_FIND = "(find in design)"
_TITLE_FIELDS = (
    ("Title", "title", None),
    ("Dwg No", "dwg_no", ("Issue", "issue")),
    ("Drawn by", "drawn_by", ("Date", "drawn_date")),
    ("Checked by", "checked_by", ("Date", "checked_date")),
    ("Approved by", "approved_by", ("Date", "approved_date")),
)
_TEXT_KEYS = ("size", "orientation", "cell_name", "title", "dwg_no", "issue", "drawn_by",
              "drawn_date", "checked_by", "checked_date", "approved_by", "approved_date",
              "dim_tolerance")
_MM_KEYS = (("marking_mm", "Marking height"), ("pin1_dia_mm", "Pin-1 circle"),
            ("body_height_mm", "Body height"), ("lid_height_mm", "Lid height"),
            ("pin_length_mm", "Pin length"), ("dim_text_mm", "Dimension text"),
            ("pin_number_mm", "Pin number text"), ("table_text_mm", "Table text"))
_FLAGS = ("side_view", "pin_outlines", "pin_numbers", "pin1_marker", "pin1_filled", "dimensions",
          "pitch_dimension", "pin_table")


class PackageWindow(tk.Toplevel):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.session = app.session
        self.title("Package Drawing")
        self.transient(master)
        self.minsize(760, 520)
        self.vars = {}
        self._loading = True
        self._build()
        self.reload()
        self._loading = False
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self.bind("<F5>", lambda e: self.build())

    # ------------------------------------------------------------- helpers

    def _var(self, key, kind=tk.StringVar):
        v = self.vars.get(key)
        if v is None:
            v = self.vars[key] = kind()
        return v

    def _entry(self, parent, key, row, col, width=10, label=None):
        if label:
            ttk.Label(parent, text=label).grid(row=row, column=col, sticky="e", padx=4, pady=2)
            col += 1
        e = ttk.Entry(parent, textvariable=self._var(key), width=width)
        e.grid(row=row, column=col, sticky="w", padx=4, pady=2)
        return e

    def _combo(self, parent, key, values, row, col, width=12, label=None):
        if label:
            ttk.Label(parent, text=label).grid(row=row, column=col, sticky="e", padx=4, pady=2)
            col += 1
        c = ttk.Combobox(parent, textvariable=self._var(key), values=values,
                         width=width, state="readonly")
        c.grid(row=row, column=col, sticky="w", padx=4, pady=2)
        return c

    def _check(self, parent, key, text, row, col, span=2):
        ttk.Checkbutton(parent, text=text, variable=self._var(key, tk.BooleanVar)).grid(
            row=row, column=col, columnspan=span, sticky="w", padx=4, pady=2)

    def _say(self, text, error=False):
        self.msg_var.set(text)
        self.msg.configure(foreground="red" if error else "")

    def _lines(self, widget):
        return [ln.strip() for ln in widget.get("1.0", "end").splitlines() if ln.strip()]

    def _set_lines(self, widget, lines):
        widget.delete("1.0", "end")
        widget.insert("1.0", "\n".join(lines or []))

    # ------------------------------------------------------------------ UI

    def _build(self):
        btns = ttk.Frame(self)
        btns.pack(side="bottom", pady=(6, 12))
        ttk.Button(btns, text="Build  (F5)", command=self.build).pack(side="left", padx=6)
        ttk.Button(btns, text="Open Drawing", command=self.open_output).pack(side="left", padx=6)
        ttk.Button(btns, text="Print Preview", command=self.print_preview).pack(side="left", padx=6)
        ttk.Button(btns, text="Close", command=self.close).pack(side="left", padx=6)
        self.msg_var = tk.StringVar(value="")
        self.msg = ttk.Label(self, textvariable=self.msg_var, wraplength=740, justify="left")
        self.msg.pack(side="bottom", anchor="w", padx=12, pady=(4, 0))

        body = ttk.Frame(self)
        body.pack(side="top", fill="both", expand=True, padx=8, pady=8)
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True, padx=4)
        right.pack(side="left", fill="both", expand=True, padx=4)

        sheet = ttk.Labelframe(left, text="Sheet")
        sheet.pack(fill="x", pady=(0, 6))
        self._combo(sheet, "size", ["A4", "A3"], 0, 0, 6, "Size:")
        self._combo(sheet, "orientation", ["landscape", "portrait"], 0, 2, 10, "Orientation:")
        self.layer_combo = self._combo(sheet, "layer", [], 1, 0, 22, "Layer:")
        self.layer_combo.grid(columnspan=3)
        self.pkg_combo = self._combo(sheet, "package_cell", [], 2, 0, 22, "Package cell:")
        self.pkg_combo.grid(columnspan=3)
        self._entry(sheet, "cell_name", 3, 0, 22, "Drawing cell:").grid(columnspan=3)
        self._combo(sheet, "scale", [_AUTO] + [_scale_text(s) for s in STANDARD_SCALES],
                    4, 0, 22, "Scale:").grid(columnspan=3)
        self.pkg_hint = ttk.Label(sheet, text="", foreground="gray")
        self.pkg_hint.grid(row=5, column=0, columnspan=4, sticky="w", padx=4)

        tb = ttk.Labelframe(left, text="Title block")
        tb.pack(fill="x", pady=(0, 6))
        for r, (label, key, extra) in enumerate(_TITLE_FIELDS):
            e = self._entry(tb, key, r, 0, 24 if extra else 40, label + ":")
            if extra is None:
                e.grid(columnspan=3)
            else:
                self._entry(tb, extra[1], r, 2, 12, extra[0] + ":")
        ttk.Label(tb, text="Blank title = '<package> PACKAGE OUTLINE'.", foreground="gray").grid(
            row=5, column=0, columnspan=4, sticky="w", padx=4)

        nb = ttk.Labelframe(left, text="Notes (one per line, under the views)")
        nb.pack(fill="both", expand=True)
        self.notes_text = tk.Text(nb, width=40, height=3, undo=True)
        self.notes_text.pack(fill="both", expand=True, padx=4, pady=4)

        mk = ttk.Labelframe(right, text="Top view -- markings and pin 1")
        mk.pack(fill="x", pady=(0, 6))
        ttk.Label(mk, text="Code markings (one line each):").grid(
            row=0, column=0, columnspan=4, sticky="w", padx=4)
        self.mark_text = tk.Text(mk, width=40, height=3, undo=True)
        self.mark_text.grid(row=1, column=0, columnspan=4, sticky="ew", padx=4, pady=2)
        self._entry(mk, "marking_mm", 2, 0, 6, "Marking height (mm):")
        self._entry(mk, "pin_number_mm", 2, 2, 6, "Pin no. text (mm):")
        self._check(mk, "pin1_marker", "Pin-1 circle", 3, 0)
        self._entry(mk, "pin1_dia_mm", 3, 2, 6, "Dia (mm):")
        self._check(mk, "pin1_filled", "Filled dot", 4, 0)
        self._check(mk, "pin_numbers", "Pin numbers", 4, 2)
        self._check(mk, "pin_outlines", "Show the pins (they are under the lid)", 5, 0, 4)
        ttk.Label(mk, text="Markings and the pin-1 circle are real sizes on the lid.",
                  foreground="gray").grid(row=6, column=0, columnspan=4, sticky="w", padx=4)

        sv = ttk.Labelframe(right, text="Side view (heights from the datasheet)")
        sv.pack(fill="x", pady=(0, 6))
        self._check(sv, "side_view", "Draw side view", 0, 0, 4)
        self._entry(sv, "body_height_mm", 1, 0, 6, "Body height (mm):")
        self._entry(sv, "lid_height_mm", 1, 2, 6, "Lid height (mm):")
        self._entry(sv, "pin_length_mm", 2, 0, 6, "Pin length (mm):")
        self._entry(sv, "pin_dia_mm", 2, 2, 6, "Pin dia (mm):")
        ttk.Label(sv, text="Blank pin dia = from the pin cell; pin length 0 = leadless.",
                  foreground="gray").grid(row=3, column=0, columnspan=4, sticky="w", padx=4)

        dm = ttk.Labelframe(right, text="Dimensions and table")
        dm.pack(fill="x", pady=(0, 6))
        self._check(dm, "dimensions", "Dimensions", 0, 0)
        self._check(dm, "pitch_dimension", "Pitch / row spacing", 0, 2)
        self._entry(dm, "dim_text_mm", 1, 0, 6, "Text (mm):")
        self._entry(dm, "dim_tolerance", 1, 2, 8, "Tolerance:")
        self._check(dm, "pin_table", "Pin function table", 2, 0)
        self._entry(dm, "table_text_mm", 2, 2, 6, "Table text (mm):")
        ttk.Label(dm, text="Pin functions: Documentation > Pin Function Table (shared), "
                           "else the netlist.", foreground="gray", wraplength=360).grid(
            row=3, column=0, columnspan=4, sticky="w", padx=4)

    # --------------------------------------------------------- load / save

    def reload(self):
        prev, self._loading = self._loading, True
        try:
            self._reload()
        finally:
            self._loading = prev

    def _reload(self):
        lib = self.session.library
        st = load_package_settings(lib)
        self.layer_combo["values"] = layer_choices(lib, colon=True, count=NUM_LAYERS)
        self.pkg_combo["values"] = [_FIND] + sorted(lib.cells)
        layer = st["layer"]
        if layer is None:
            from ..io.techfile import load_topview_settings
            layer = load_topview_settings(lib).get("result_layer", -1)
        try:
            layer = lib.layers.resolve(layer) if layer is not None and layer != -1 else None
        except Exception:
            layer = None
        self._var("layer").set(layer_label(lib, layer, colon=True) if layer is not None else "")
        self._var("package_cell").set(st["package_cell"] or _FIND)
        for key in _TEXT_KEYS:
            self._var(key).set(st.get(key) or "")
        for key, _n in _MM_KEYS:
            self._var(key).set(f"{float(st[key]):g}")
        self._var("pin_dia_mm").set("" if st.get("pin_dia_mm") is None else f"{st['pin_dia_mm']:g}")
        for key in _FLAGS:
            self._var(key, tk.BooleanVar).set(bool(st.get(key)))
        self._var("scale").set(_scale_text(float(st["scale"])) if st["scale"] else _AUTO)
        self._set_lines(self.mark_text, st.get("markings"))
        self._set_lines(self.notes_text, st.get("notes"))
        design = st["design_cell"] or lib.top_cell_name
        pkg = st["package_cell"] or (find_package_cell(lib, design) if design in lib.cells else None)
        if pkg:
            n = len(package_pins(lib, pkg))
            self.pkg_hint.configure(text=f"Package: {pkg} ({n} numbered pins)")
        else:
            self.pkg_hint.configure(text="No package with numbered pins found in the design.")

    def _collect(self):
        g = lambda k: self._var(k).get().strip()
        st = {k: g(k) for k in _TEXT_KEYS}
        st["cell_name"] = st["cell_name"] or "PKGDWG"
        for key, name in _MM_KEYS:
            try:
                v = float(g(key))
            except ValueError:
                raise ValueError(f"{name} must be a number (mm).")
            if v < 0 or (v == 0 and key not in ("lid_height_mm", "pin_length_mm")):
                raise ValueError(f"{name} must be greater than zero.")
            st[key] = v
        t = g("pin_dia_mm")
        try:
            st["pin_dia_mm"] = float(t) if t else None
        except ValueError:
            raise ValueError("Pin dia must be a number (mm) or blank.")
        for key in _FLAGS:
            st[key] = bool(self._var(key, tk.BooleanVar).get())
        try:
            st["layer"] = int(g("layer").split(":", 1)[0])
        except ValueError:
            raise ValueError("Pick a drawing layer.")
        pkg = g("package_cell")
        st["package_cell"] = None if not pkg or pkg == _FIND else pkg
        sc = g("scale")
        if sc and sc != _AUTO:
            a, b = sc.split(":")
            st["scale"] = float(a) / float(b)
        else:
            st["scale"] = None
        st["markings"] = self._lines(self.mark_text)
        st["notes"] = self._lines(self.notes_text)
        return st

    def save_settings(self):
        try:
            save_package_settings(self.session.library, self._collect())
            return True
        except ValueError:
            return False

    def close(self):
        try:
            self.save_settings()
        finally:
            self.destroy()

    # ------------------------------------------------------------- actions

    def build(self):
        try:
            settings = self._collect()
        except ValueError as e:
            self._say(str(e), error=True)
            return
        try:
            r = self.session.generate_package_drawing(**settings)
        except (LayoutError, CellError) as e:
            self._say(str(e), error=True)
            return
        layer = self.session.library.layers[settings["layer"]]
        if not layer.visible:
            layer.visible = True
        self.app.refresh_all()
        f = r["facts"]
        text = (f"Built {r['cell']} of {r['package']}: {f['length_mm']:g} x {f['width_mm']:g} mm, "
                f"{f['pins']} pins, scale {_scale_text(r['scale'])}; pin functions from "
                f"{r['pin_functions_from']}.")
        if r["warnings"]:
            text += "\n" + "\n".join(r["warnings"])
        self._say(text)
        self.app.status.set(f"PKGDRAW: built {r['cell']} at {_scale_text(r['scale'])}")
        self.open_output()

    def _output_name(self):
        return self._var("cell_name").get().strip() or "PKGDWG"

    def open_output(self):
        name = self._output_name()
        if name not in self.session.library.cells:
            self._say(f"There is no {name} cell yet -- Build first.", error=True)
            return
        self.session.use_cell(name)
        self.app.canvas.set_cell(name)
        try:
            self.app.cell_var.set(name)
        except Exception:
            pass
        self.app.canvas.fit_view()

    def print_preview(self):
        name = self._output_name()
        if name not in self.session.library.cells:
            self._say(f"There is no {name} cell yet -- Build first.", error=True)
            return
        try:
            path = self.session.print_cell(name, scale=1.0)
        except Exception as e:
            self._say(f"Print preview failed: {e}", error=True)
            return
        webbrowser.open("file:///" + os.path.abspath(path).replace(os.sep, "/"))
        self._say(f"Print preview written to {path}")


def open_package_window(app):
    """Documentation > Package Drawing... . One window per App."""
    win = getattr(app, "_package_window", None)
    if win is not None and win.winfo_exists():
        win.reload()
        win.lift()
        win.focus_set()
        return win
    win = PackageWindow(app, app)
    app._package_window = win
    return win

# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Documentation > Resistor Table... and Documentation > Pin Function Table...

Small front ends to Session.generate_resistor_table() and
Session.generate_pin_function_table() (RESTABLE / PINTABLE): pick the
cell, the layer and the text size, Generate. Each table is rebuilt in its
own cell on every Generate; place it with Create > Instance, or let the
Assembly Drawing pick it up.

The pin function table starts from the pin functions the Assembly Drawing
window saved; with none saved, each pin takes the net on its I/O pad
(IO.<pin>, else a connector pin <J..>.<pin>) from the netlist. Edits made
here are saved back into the Assembly Drawing settings, so both agree.
"""

import re
import tkinter as tk
from tkinter import ttk

from ..core.errors import LayoutError
from ..core.layers import NUM_LAYERS
from ..core.units import mm_to_dbu
from ..io.techfile import load_net_names, load_resistor_list, load_topview_settings
from ..scripting.assembly import (_GEN_TEXT_DBU, _PIN_COLS, _PIN_ROW, _RES_COLS, _RES_ROW,
                                  _group_size, guess_pin_count, load_assembly_settings,
                                  save_assembly_settings)
from . import dialogs
from .layer_util import layer_choices, parse_layer_choice


def default_layer(library) -> int:
    """The Assembly Drawing's layer, else the Top View result layer, else
    a layer named like "Document"/"Drawing", else 0."""
    st = load_assembly_settings(library)
    if st.get("layer") is not None and int(st["layer"]) >= 0:
        return int(st["layer"])
    try:
        tv = int(load_topview_settings(library).get("result_layer", -1))
    except Exception:
        tv = -1
    if tv >= 0:
        return tv
    for i in range(NUM_LAYERS):
        nm = (library.layers[i].name or "").lower()
        if "document" in nm or "drawing" in nm:
            return i
    return 0


def pins_from_netlist(library, pin_count: int) -> dict:
    """{pin: net} for 1..pin_count from the design's net names: the net on
    I/O pad IO.<pin>, else on a connector pin (J30.<pin> ...)."""
    names = load_net_names(library)
    out = {}
    conn = {}
    for key, net in names.items():
        ref, _, pin = key.partition(".")
        if not pin.isdigit():
            continue
        if ref.upper() == "IO":
            out[int(pin)] = net
        elif re.fullmatch(r"(?i)(J|P|CN|X)\d+", ref):
            conn.setdefault(int(pin), net)
    for p, net in conn.items():
        out.setdefault(p, net)
    return {p: n for p, n in out.items() if 1 <= p <= pin_count
            and not n.lower().startswith("unconnected")}


class _TableWindow(tk.Toplevel):
    TITLE = ""
    CELL = ""

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.session = app.session
        self.title(self.TITLE)
        self.transient(master)
        self.resizable(True, True)
        lib = self.session.library
        f = ttk.Frame(self, padding=10)
        f.pack(fill="both", expand=True)
        self.body = f
        self.cell_var = tk.StringVar(value=self.CELL)
        self.layer_var = tk.StringVar(value=layer_choices(lib, colon=True)[default_layer(lib)])
        self.text_var = tk.StringVar(value=str(load_assembly_settings(lib).get("table_text_mm", 2.5)))
        self.line_var = tk.StringVar(value=str(load_assembly_settings(lib).get("table_line_mm", 0.25)))
        self.place_var = tk.BooleanVar(value=False)
        r = 0
        for label, w in (("Table cell:", ttk.Entry(f, textvariable=self.cell_var, width=24)),
                         ("Layer:", ttk.Combobox(f, textvariable=self.layer_var, width=30,
                                                 values=layer_choices(lib, colon=True),
                                                 state="readonly")),
                         ("Text height (mm):", ttk.Entry(f, textvariable=self.text_var, width=8)),
                         ("Line width (mm):", ttk.Entry(f, textvariable=self.line_var, width=8))):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=2)
            w.grid(row=r, column=1, sticky="w", pady=2)
            r += 1
        self.row = self._extra(f, r)
        ttk.Checkbutton(f, text="Place it in the current cell (beside the design)",
                        variable=self.place_var).grid(row=self.row, column=0, columnspan=2,
                                                      sticky="w", pady=(6, 2))
        b = ttk.Frame(f)
        b.grid(row=self.row + 1, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(b, text="Generate", command=self._generate).pack(side="left", padx=4)
        ttk.Button(b, text="Close", command=self.destroy).pack(side="left")
        self.status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.status_var, wraplength=420).grid(
            row=self.row + 2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        f.columnconfigure(1, weight=1)

    def _extra(self, f, r) -> int:
        return r

    def _common(self):
        cell = self.cell_var.get().strip()
        if not cell:
            raise ValueError("Give the table a cell name.")
        layer = parse_layer_choice(self.layer_var.get())
        if layer is None:
            raise ValueError("Pick a layer.")
        try:
            tmm = float(self.text_var.get())
            lmm = float(self.line_var.get())
        except ValueError:
            raise ValueError("Text height and line width are numbers in mm.")
        if tmm <= 0 or lmm <= 0:
            raise ValueError("Text height and line width must be above zero.")
        k = mm_to_dbu(tmm) / _GEN_TEXT_DBU
        return cell, layer, k, mm_to_dbu(lmm)

    def _build(self, cell, layer, k, line):
        raise NotImplementedError

    def _generate(self):
        try:
            cell, layer, k, line = self._common()
            with self.session.batch():
                self._build(cell, layer, k, line)
                placed = self._place(cell) if self.place_var.get() else ""
        except (ValueError, LayoutError) as e:
            dialogs.show_error(self.TITLE, str(e), parent=self)
            return
        self.session._notify()
        self.status_var.set(f"Generated cell {cell}{placed}. Create > Instance places it; "
                            "the Assembly Drawing builds its own copy.")

    def _place(self, cell) -> str:
        """An instance of the table to the right of the current cell's
        contents (the table cell itself is never placed into itself)."""
        lib = self.session.library
        cur = self.session.current_cell_name
        if not cur or cur == cell:
            return ""
        c = lib.cells[cur]
        c.srefs[:] = [r for r in c.srefs if r.cell_name != cell]
        x0, y0, x1, y1 = lib.cell_bbox(cur)
        tx0, ty0, tx1, ty1 = lib.cell_bbox(cell)
        gap = max(1000, (x1 - x0) // 20)
        c.add_sref(cell, (int(x1 + gap - tx0), int(y1 - ty1)))
        return f", placed in {cur}"


class ResistorTableWindow(_TableWindow):
    TITLE = "Resistor Table"
    CELL = "RESTABLE"

    def _extra(self, f, r):
        n = len(load_resistor_list(self.session.library))
        ttk.Label(f, text=(f"{n} resistor(s) from the Resistor Designer: ref des, value, "
                           "tolerance, aim value and ink." if n else
                           "No resistors yet -- design them in Tools > Resistor Designer first."),
                  wraplength=420).grid(row=r, column=0, columnspan=2, sticky="w", pady=(6, 0))
        return r + 1

    def _build(self, cell, layer, k, line):
        self.session.generate_resistor_table(
            cell, layer, row_height=_RES_ROW * k, col_widths=tuple(c * k for c in _RES_COLS),
            text_height=_GEN_TEXT_DBU * k, line_layer=layer, line_width=line)


class PinTableWindow(_TableWindow):
    TITLE = "Pin Function Table"
    CELL = "PINTABLE"

    def _extra(self, f, r):
        lib = self.session.library
        design = lib.top_cell_name or self.session.current_cell_name
        guess = guess_pin_count(lib, design) if design in lib.cells else None
        st = load_assembly_settings(lib)
        self.pins_var = tk.StringVar(value=str(st.get("pin_count") or guess or 20))
        self.group_var = tk.StringVar(value=str(st.get("pins_per_group") or 10))
        ttk.Label(f, text="Pins:").grid(row=r, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.pins_var, width=8).grid(row=r, column=1, sticky="w")
        ttk.Label(f, text="Pins per column:").grid(row=r + 1, column=0, sticky="w", pady=2)
        ttk.Entry(f, textvariable=self.group_var, width=8).grid(row=r + 1, column=1, sticky="w")
        hdr = ttk.Frame(f)
        hdr.grid(row=r + 2, column=0, columnspan=2, sticky="ew", pady=(8, 2))
        ttk.Label(hdr, text="Pin functions (pin = function; blank = empty cell):").pack(side="left")
        ttk.Button(hdr, text="From Netlist", command=self._fill_from_netlist).pack(side="right")
        self.fn_text = tk.Text(f, width=40, height=12)
        self.fn_text.grid(row=r + 3, column=0, columnspan=2, sticky="nsew")
        f.rowconfigure(r + 3, weight=1)
        fns = st.get("pin_functions") or {}
        if fns:
            self._set_fns({int(p): v for p, v in fns.items()})
        else:
            self._fill_from_netlist()
        return r + 4

    def _set_fns(self, fns):
        self.fn_text.delete("1.0", "end")
        for p in sorted(fns):
            self.fn_text.insert("end", f"{p} = {fns[p]}\n")

    def _pin_count(self) -> int:
        try:
            n = int(self.pins_var.get())
        except ValueError:
            raise ValueError("Pins is a whole number.")
        if n <= 0:
            raise ValueError("Pins must be above zero.")
        return n

    def _fill_from_netlist(self):
        try:
            n = self._pin_count()
        except ValueError:
            n = 400
        fns = pins_from_netlist(self.session.library, n)
        self._set_fns(fns)
        if hasattr(self, "status_var"):
            self.status_var.set(f"{len(fns)} pin(s) named from the netlist." if fns else
                                "No I/O pad or connector nets in the netlist (Tools > Read Netlist).")

    def _functions(self, n) -> dict:
        fns = {}
        for i, line in enumerate(self.fn_text.get("1.0", "end").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            sep = "=" if "=" in line else (":" if ":" in line else None)
            if sep is None:
                raise ValueError(f"Line {i}: write it as  <pin> = <function>")
            pin, fn = (s.strip() for s in line.split(sep, 1))
            if not pin.isdigit() or not 1 <= int(pin) <= n:
                raise ValueError(f"Line {i}: pin {pin!r} is not 1..{n}")
            if fn:
                fns[int(pin)] = fn
        return fns

    def _build(self, cell, layer, k, line):
        n = self._pin_count()
        try:
            want = int(self.group_var.get())
        except ValueError:
            raise ValueError("Pins per column is a whole number.")
        fns = self._functions(n)
        g = _group_size(n, want)
        self.session.generate_pin_function_table(
            cell, layer, n, pins_per_group=g, functions=fns,
            row_height=_PIN_ROW * k, col_widths=tuple(c * k for c in _PIN_COLS),
            text_height=_GEN_TEXT_DBU * k, line_layer=layer, line_width=line)
        lib = self.session.library
        st = load_assembly_settings(lib)
        st.update({"pin_count": n, "pins_per_group": want,
                   "pin_functions": {str(p): v for p, v in fns.items()}})
        save_assembly_settings(lib, st, remember=False)


def _open(app, attr, cls):
    win = getattr(app, attr, None)
    if win is not None and win.winfo_exists():
        win.lift()
        win.focus_set()
        return win
    win = cls(app, app)
    setattr(app, attr, win)
    return win


def open_resistor_table_window(app):
    """Documentation > Resistor Table..."""
    return _open(app, "_restable_window", ResistorTableWindow)


def open_pin_table_window(app):
    """Documentation > Pin Function Table..."""
    return _open(app, "_pintable_window", PinTableWindow)

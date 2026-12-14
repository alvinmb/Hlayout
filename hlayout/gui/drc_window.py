# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Design Rule Check (DRC) tool -- Tools > DRC...

A rule table (kind, layer(s), value, name, colour) persisted into the
current design's technology file (hlayout.io.techfile.load_drc_rules()
/ save_drc_rules(), the same tech_params-blob pattern as every other
process rule set in this tool -- see the Thick-Film Resistor
Designer's design/geometry rules), plus a Run DRC button that checks
those rules against the current cell (descending into every placed
cell instance the same way Mask Operations does -- see
hlayout.core.maskops/hlayout.core.drc) and lists what it finds.

Each rule is persisted the moment it's added/edited/deleted (there's
no separate "Save Rules" step to forget), since a DRC rule set is
process configuration, not per-session scratch state -- the same
reasoning Setup > Technology Properties (Resistors tab) uses.

Each rule carries its own display colour (DrcRule.color, a "" default
meaning "not picked yet"), settable per rule in the Add/Edit Rule
dialog the same way a layer's colour is picked in LayerPanel -- a
click-to-open swatch, tkinter.colorchooser.askcolor. Both the rule
table and the violations table below it tint each row with its rule's
colour (via a per-colour ttk Treeview tag), so with several rule kinds
active the violation list reads at a glance by error type instead of
needing the Rule column to be scanned for each row.
"""

import tkinter as tk
from tkinter import colorchooser, ttk

from . import dialogs
from .fonts import section_header_font
from ..core.drc import (ANGLE_KINDS, BOND_KINDS, DEFAULT_BOND_MAX_ANGLE, DRC_RULE_KINDS, MAX_KINDS,
                        TWO_LAYER_KINDS, DrcRule, bond_rules_from_settings)
from ..core.errors import LayoutError
from ..io import toolsets
from ..io.techfile import DRC_RULES_KEY, load_bond_rules, load_drc_rules, save_drc_rules
from ..core.units import DBU_MM, dbu_to_mm, mm_to_dbu
from .layer_util import layer_choices as _layer_choices, layer_label as _layer_label, parse_layer_choice as _parse_layer_choice

# Default palette a new rule's colour is picked from (cycling), so
# every rule has a visible, distinct colour from the moment it's
# created rather than starting out uncoloured -- the user is still
# free to override it via the swatch in the Add/Edit Rule dialog.
# Same palette LayerTable seeds its 64 layers from (hlayout.core.
# layers._DEFAULT_COLORS), duplicated here rather than imported since
# it's a GUI display default, not something the layer table itself
# should be reached into for.
_DEFAULT_RULE_COLORS = [
    "#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231",
    "#911eb4", "#46f0f0", "#f032e6", "#bcf60c", "#fabebe",
]


def _next_default_color(existing_count):
    return _DEFAULT_RULE_COLORS[existing_count % len(_DEFAULT_RULE_COLORS)]


def _contrast_text_color(hex_color):
    """Black or white, whichever reads better on hex_color -- so a row
    tinted with a user-picked colour (which could be dark or light)
    keeps its text legible either way."""
    try:
        r = int(hex_color[1:3], 16)
        g = int(hex_color[3:5], 16)
        b = int(hex_color[5:7], 16)
    except (ValueError, IndexError):
        return "#000000"
    # Perceived luminance (ITU-R BT.601).
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
    return "#000000" if luminance > 0.55 else "#ffffff"


def _value_to_display(kind, value):
    """DRC rule storage stays in DBU (DBU^2 for MIN_AREA) -- convert to
    the mm-based units shown in the dialog/table. Area scales as the
    square of the linear DBU->mm factor, so MIN_AREA needs its own
    conversion rather than dbu_to_mm()."""
    if kind in ANGLE_KINDS:
        return value                    # degrees, stored as is
    if kind == "MIN_AREA":
        return value * DBU_MM * DBU_MM
    return dbu_to_mm(value)


def _display_to_value(kind, display_value):
    if kind in ANGLE_KINDS:
        return float(display_value)
    if kind == "MIN_AREA":
        return display_value / (DBU_MM * DBU_MM)
    return float(mm_to_dbu(display_value))


def _unit(kind):
    if kind in ANGLE_KINDS:
        return "deg"
    return "mm²" if kind == "MIN_AREA" else "mm"


def bond_rules_from_setup(library, existing=()):
    """The wire-bond DRC rules from Setup > Technology Properties (Wire Bonds tab) (see
    hlayout.core.drc.bond_rules_from_settings)."""
    return bond_rules_from_settings(load_bond_rules(library), existing)


class RuleDialog(tk.Toplevel):
    """Modal Add/Edit form for one DRC rule."""

    def __init__(self, parent, library, rule: DrcRule = None, existing_count=0):
        super().__init__(parent)
        self.title("Add DRC Rule" if rule is None else "Edit DRC Rule")
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.library = library
        self.result = None
        # The colour this rule's rows are tinted with in the rule/
        # violation tables (see DrcWindow._row_tag). A rule loaded
        # from an older technology file may have no colour saved yet
        # ("") -- treat that the same as a brand-new rule and hand it
        # the next default rather than leaving it uncoloured.
        self.color = (rule.color if rule and rule.color else _next_default_color(existing_count))
        self._build(rule)
        self.bind("<Return>", lambda e: self._accept())
        self.bind("<Escape>", lambda e: self.destroy())

    def _build(self, rule):
        form = ttk.Frame(self, padding=16)
        form.pack(fill="both", expand=True)

        ttk.Label(form, text="Name:").grid(row=0, column=0, sticky="e", padx=4, pady=4)
        self.name_var = tk.StringVar(value=rule.name if rule else "")
        ttk.Entry(form, textvariable=self.name_var, width=22).grid(
            row=0, column=1, sticky="w", padx=4, pady=4)

        # Colour this rule's rows are tinted with in the rule/violation
        # tables -- click the swatch to change it, same interaction as
        # a layer's colour swatch in LayerPanel.
        ttk.Label(form, text="Color:").grid(row=0, column=2, sticky="e", padx=(16, 4), pady=4)
        self.color_swatch = tk.Label(form, bg=self.color, width=3, relief="sunken", cursor="hand2")
        self.color_swatch.grid(row=0, column=3, sticky="w", padx=4, pady=4)
        self.color_swatch.bind("<Button-1>", lambda e: self._pick_color())

        ttk.Label(form, text="Kind:").grid(row=1, column=0, sticky="e", padx=4, pady=4)
        self.kind_var = tk.StringVar(value=rule.kind if rule else DRC_RULE_KINDS[0])
        kind_combo = ttk.Combobox(form, textvariable=self.kind_var, width=20, state="readonly",
                                   values=list(DRC_RULE_KINDS))
        kind_combo.grid(row=1, column=1, sticky="w", padx=4, pady=4)

        ttk.Label(form, text="Layer A:").grid(row=2, column=0, sticky="e", padx=4, pady=4)
        self.a_var = tk.StringVar(value=_layer_label(self.library, rule.layer_a) if rule else "")
        a_combo = ttk.Combobox(form, textvariable=self.a_var, width=22, state="readonly",
                                values=_layer_choices(self.library))
        a_combo.grid(row=2, column=1, sticky="w", padx=4, pady=4)

        self.b_label = ttk.Label(form, text="Layer B:")
        self.b_label.grid(row=3, column=0, sticky="e", padx=4, pady=4)
        self.b_var = tk.StringVar(
            value=_layer_label(self.library, rule.layer_b) if rule and rule.layer_b is not None else "")
        self.b_combo = ttk.Combobox(form, textvariable=self.b_var, width=22, state="readonly",
                                     values=_layer_choices(self.library))
        self.b_combo.grid(row=3, column=1, sticky="w", padx=4, pady=4)

        self.value_label_var = tk.StringVar(value="Value (mm):")
        ttk.Label(form, textvariable=self.value_label_var).grid(
            row=4, column=0, sticky="e", padx=4, pady=4)
        _initial_kind = rule.kind if rule else DRC_RULE_KINDS[0]
        self.value_var = tk.DoubleVar(
            value=_value_to_display(_initial_kind, rule.value) if rule else 0.0)
        ttk.Spinbox(form, from_=0.000001, to=1e6, increment=0.001, textvariable=self.value_var, width=14).grid(
            row=4, column=1, sticky="w", padx=4, pady=4)

        self.hint_var = tk.StringVar(value="")
        ttk.Label(form, textvariable=self.hint_var, foreground="#888888", wraplength=320,
                  justify="left").grid(row=5, column=0, columnspan=2, sticky="w", padx=4, pady=(6, 0))

        self.error_var = tk.StringVar(value="")
        ttk.Label(form, textvariable=self.error_var, foreground="red", wraplength=320,
                  justify="left").grid(row=6, column=0, columnspan=2, sticky="w", padx=4)

        btn_row = ttk.Frame(self)
        btn_row.pack(pady=(0, 12))
        ttk.Button(btn_row, text="OK", command=self._accept).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side="left", padx=6)

        kind_combo.bind("<<ComboboxSelected>>", lambda e: self._sync())
        self._sync()

    _HINTS = {
        "MIN_WIDTH": "Every feature on Layer A must be at least Value mm wide everywhere.",
        "MIN_AREA": "Every connected shape on Layer A must have area >= Value mm².",
        "MIN_SPACE": "Every pair of distinct shapes on Layer A must be >= Value mm apart.",
        "MIN_SPACE_BETWEEN": "Every shape on Layer A must be >= Value mm from every "
                              "non-overlapping shape on Layer B.",
        "MIN_ENCLOSURE": "Every shape on Layer B must be enclosed by Layer A by >= Value "
                          "mm on all sides (e.g. metal enclosing a via).",
        "EDGE_CLEARANCE": "Layer A is a conductor, Layer B the substrate. Every shape on Layer A "
                           "must be on the substrate and at least Value mm in from its edge "
                           "(a closed outline path counts as the area it encloses).",
        "BOND_MIN_LENGTH": "Layer A is the bond layer. Every wire bond must span at least "
                            "Value mm end to end.",
        "BOND_MAX_LENGTH": "Layer A is the bond layer. Every wire bond must span at most "
                            "Value mm end to end.",
        "BOND_MAX_ANGLE": "Layer A is the bond layer, Layer B a die-pad layer. Where a wire "
                           "lands on a bare-die pad it must leave within Value degrees of the "
                           "outward normal of the nearest die edge.",
        "SCHEMATIC": "The schematic is the single source of truth: the layout is compared with "
                      "the schematic's netlist (the one Read Netlist last read) and every "
                      "difference is reported -- parts missing or extra, shorts, opens, header "
                      "pins wired differently, stale net names, resistor values. Layer and "
                      "value aren't used.",
    }

    def _sync(self):
        kind = self.kind_var.get()
        two_layer = kind in TWO_LAYER_KINDS
        self.b_combo.configure(state="readonly" if two_layer else "disabled")
        self.hint_var.set(self._HINTS.get(kind, ""))
        # Re-express the current value in the new kind's units when the
        # kind changes (MIN_AREA is mm^2, everything else is linear mm)
        # rather than leaving a stale number that now means something
        # else.
        prev_kind = getattr(self, "_last_kind", kind)
        if prev_kind != kind and (prev_kind in ANGLE_KINDS) != (kind in ANGLE_KINDS):
            # an angle and a length don't convert: start from a sensible value
            self.value_var.set(DEFAULT_BOND_MAX_ANGLE if kind in ANGLE_KINDS else 0.3)
        elif prev_kind != kind:
            try:
                current_dbu = _display_to_value(prev_kind, self.value_var.get())
                self.value_var.set(_value_to_display(kind, current_dbu))
            except tk.TclError:
                pass
        self._last_kind = kind
        self.value_label_var.set(f"Value ({_unit(kind)}):")

    def _pick_color(self):
        rgb, hexcolor = colorchooser.askcolor(color=self.color, title="Rule colour",
                                               parent=self)
        if hexcolor:
            self.color = hexcolor
            self.color_swatch.configure(bg=hexcolor)

    def _accept(self):
        kind = self.kind_var.get()
        layer_a = _parse_layer_choice(self.a_var.get())
        if layer_a is None:
            self.error_var.set("Pick Layer A.")
            return
        layer_b = None
        if kind in TWO_LAYER_KINDS:
            layer_b = _parse_layer_choice(self.b_var.get())
            if layer_b is None:
                self.error_var.set("Pick Layer B.")
                return
        try:
            value = _display_to_value(kind, self.value_var.get())
        except tk.TclError:
            self.error_var.set("Value must be a number.")
            return
        try:
            rule = DrcRule(kind=kind, layer_a=layer_a, layer_b=layer_b, value=value,
                            name=self.name_var.get().strip(), color=self.color)
        except LayoutError as e:
            self.error_var.set(str(e))
            return
        self.result = rule
        self.destroy()


class DrcWindow(tk.Toplevel):
    """Tools > DRC... . `library` is the current design's Library;
    rules are loaded from it on open and persisted back into it
    immediately on every add/edit/delete. `app` is the main App (used
    to run DRC against the live session and, if requested, draw
    violation markers into the design and refresh the canvas)."""

    def __init__(self, master, library, app=None):
        super().__init__(master)
        self.title("Design Rule Check (DRC)")
        self.geometry("1000x700")
        self.library = library
        self.app = app
        # A design with no rules of its own starts from the last-used
        # rule set rather than an empty table (see hlayout.io.toolsets).
        toolsets.seed_from_last_used(library, DRC_RULES_KEY)
        self.rules = [DrcRule.from_dict(r) for r in load_drc_rules(library)]
        self.violations = []
        self._row_tags = {}  # Treeview -> set of colour-tag names already configured on it
        # A rule saved before per-rule colour existed loads with
        # color="" -- give it one now rather than leaving it
        # uncoloured in the tables below, and persist that assignment
        # so it's stable across reopening this window.
        backfilled = False
        for i, rule in enumerate(self.rules):
            if not rule.color:
                rule.color = _next_default_color(i)
                backfilled = True
        if backfilled:
            self._persist()
        self._build()
        self._refresh_rules()
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _build(self):
        toolbar = ttk.Frame(self, padding=6)
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="Add Rule...", command=self._add_rule).pack(side="left", padx=2)
        ttk.Button(toolbar, text="Edit Rule...", command=self._edit_rule).pack(side="left", padx=2)
        ttk.Button(toolbar, text="Delete Rule", command=self._delete_rule).pack(side="left", padx=2)
        ttk.Button(toolbar, text="Add Bond Rules", command=self._add_bond_rules).pack(side="left", padx=2)
        ttk.Button(toolbar, text="Add Schematic Check",
                   command=self._add_schematic_rule).pack(side="left", padx=2)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(toolbar, text="Run DRC", command=self._run_drc).pack(side="left", padx=2)

        self.mark_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text="Mark violations on layer:",
                         variable=self.mark_var).pack(side="left", padx=(16, 2))
        self.error_layer_var = tk.StringVar(value="")
        ttk.Combobox(toolbar, textvariable=self.error_layer_var, width=16, state="readonly",
                     values=_layer_choices(self.library)).pack(side="left", padx=2)

        ttk.Button(toolbar, text="Close", command=self.destroy).pack(side="right", padx=2)
        ttk.Button(toolbar, text="About", command=self._about).pack(side="right", padx=2)

        body = ttk.Panedwindow(self, orient="vertical")
        body.pack(fill="both", expand=True, padx=4, pady=4)

        # Bold, but otherwise tracking whatever size TkDefaultFont is
        # currently set to (see App._apply_global_font_size and
        # hlayout.gui.fonts.section_header_font) rather than a
        # hardcoded point size that would drift out of sync with the
        # rest of the app's font size -- same pattern as LayerPanel's
        # own header row.
        section_font = section_header_font(self)

        top = ttk.Frame(body)
        ttk.Label(top, text="RULES", foreground="#3fb950",
                  font=section_font).pack(anchor="w", padx=4, pady=(4, 0))
        rule_cols = ("name", "kind", "layer_a", "layer_b", "value")
        self.rule_table = ttk.Treeview(top, columns=rule_cols, show="headings", height=8)
        for col, heading, width in [
            ("name", "Name", 120), ("kind", "Kind", 140), ("layer_a", "Layer A", 100),
            ("layer_b", "Layer B", 100), ("value", "Value", 100),
        ]:
            self.rule_table.heading(col, text=heading)
            self.rule_table.column(col, width=width, anchor="center")
        self.rule_table.pack(fill="both", expand=True, padx=4, pady=4)
        body.add(top, weight=1)

        bottom = ttk.Frame(body)
        ttk.Label(bottom, text="VIOLATIONS", foreground="#f78166",
                  font=section_font).pack(anchor="w", padx=4, pady=(4, 0))
        viol_cols = ("rule", "cell", "message")
        self.viol_table = ttk.Treeview(bottom, columns=viol_cols, show="headings", height=12)
        for col, heading, width in [
            ("rule", "Rule", 160), ("cell", "Cell", 120), ("message", "Message", 400),
        ]:
            self.viol_table.heading(col, text=heading)
            self.viol_table.column(col, width=width, anchor="w")
        self.viol_table.pack(fill="both", expand=True, padx=4, pady=4)
        self.viol_table.bind("<<TreeviewSelect>>", lambda e: self._show_selected())
        self.viol_table.bind("<Double-Button-1>", lambda e: self._show_selected(zoom=True))
        nav = ttk.Frame(bottom)
        nav.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Label(nav, text="Click a violation to zoom to it on the layout.",
                  foreground="#8b949e").pack(side="left")
        ttk.Button(nav, text="Clear Markers", command=self._clear_markers).pack(side="right", padx=2)
        ttk.Button(nav, text="Show All", command=self._show_all).pack(side="right", padx=2)
        ttk.Button(nav, text="Next \u25b6", command=lambda: self._step(1)).pack(side="right", padx=2)
        ttk.Button(nav, text="\u25c0 Previous", command=lambda: self._step(-1)).pack(
            side="right", padx=2)
        body.add(bottom, weight=2)

        status = ttk.Frame(self, padding=(6, 3))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="")
        ttk.Label(status, textvariable=self.status_var, foreground="#8b949e").pack(side="left")

    # -- rules ---------------------------------------------------------
    def _row_tag(self, tree, hex_color):
        """Return (creating if needed) a ttk Treeview tag on `tree`
        that tints a row's background with hex_color and its text with
        a contrasting black/white -- one tag per distinct colour, since
        that's the unit tag_configure works in, shared across however
        many rows happen to use that colour."""
        if not hex_color:
            return ()
        tag = "rulecolor_" + hex_color.lstrip("#").lower()
        if tag not in self._row_tags.setdefault(tree, set()):
            tree.tag_configure(tag, background=hex_color, foreground=_contrast_text_color(hex_color))
            self._row_tags[tree].add(tag)
        return (tag,)

    def _refresh_rules(self):
        self.rule_table.delete(*self.rule_table.get_children())
        for i, rule in enumerate(self.rules):
            display_value = _value_to_display(rule.kind, rule.value)
            op = "≤ " if rule.kind in MAX_KINDS else ""
            sch = rule.kind == "SCHEMATIC"
            self.rule_table.insert("", "end", iid=str(i), values=(
                rule.name, rule.kind,
                "schematic netlist" if sch else _layer_label(self.library, rule.layer_a),
                _layer_label(self.library, rule.layer_b) if rule.layer_b is not None else "",
                "" if sch else f"{op}{display_value:g} {_unit(rule.kind)}",
            ), tags=self._row_tag(self.rule_table, rule.color))
        self.status_var.set(f"{len(self.rules)} rule(s) saved to the technology file")

    def _persist(self):
        save_drc_rules(self.library, self.rules)
        # Written through to disk now, so the rules survive closing
        # HLayout without saving the design.
        toolsets.remember(self.library, [DRC_RULES_KEY], app=self.app)

    def _current_rule_row(self):
        sel = self.rule_table.selection()
        return int(sel[0]) if sel else -1

    def _add_rule(self):
        dlg = RuleDialog(self, self.library, existing_count=len(self.rules))
        self.wait_window(dlg)
        if dlg.result is not None:
            self.rules.append(dlg.result)
            self._persist()
            self._refresh_rules()

    def _edit_rule(self):
        row = self._current_rule_row()
        if row < 0:
            dialogs.show_info("Edit Rule", "Select a rule first.", parent=self)
            return
        dlg = RuleDialog(self, self.library, rule=self.rules[row], existing_count=row)
        self.wait_window(dlg)
        if dlg.result is not None:
            self.rules[row] = dlg.result
            self._persist()
            self._refresh_rules()

    def _add_bond_rules(self):
        """Wire-bond length and departure-angle rules, filled in from
        Setup > Technology Properties (Wire Bonds tab) (bond layer, min/max length, die-pad
        layers) with a 45-degree max angle; rules already in the table
        are not added twice."""
        try:
            new = bond_rules_from_setup(self.library, self.rules)
        except LayoutError as e:
            dialogs.show_info("Add Bond Rules", str(e), parent=self)
            return
        if not new:
            dialogs.show_info("Add Bond Rules", "The bond rules are already in the table.",
                              parent=self)
            return
        for rule in new:
            rule.color = _next_default_color(len(self.rules))
            self.rules.append(rule)
        self._persist()
        self._refresh_rules()
        note = "" if any(r.kind == "BOND_MAX_ANGLE" for r in self.rules) else \
            "\n\nNo die-pad layer is set in Setup > Technology Properties (Wire Bonds tab), so no angle rule was added."
        dialogs.show_info("Add Bond Rules", f"Added {len(new)} rule(s). Edit a rule to change "
                          f"its limit.{note}", parent=self)

    def _add_schematic_rule(self):
        """The SCHEMATIC rule: the layout checked against the schematic's
        netlist on every Run DRC (hlayout.scripting.schematic_check)."""
        if any(r.kind == "SCHEMATIC" for r in self.rules):
            dialogs.show_info("Add Schematic Check", "The schematic check is already in the "
                              "table.", parent=self)
            return
        rule = DrcRule(kind="SCHEMATIC", layer_a=0, value=1.0, name="SCHEMATIC")
        rule.color = _next_default_color(len(self.rules))
        self.rules.append(rule)
        self._persist()
        self._refresh_rules()
        dialogs.show_info("Add Schematic Check", "Added. Run DRC compares the layout with the "
                          "schematic's netlist (the one Read Netlist last read) and lists every "
                          "difference.", parent=self)

    def _delete_rule(self):
        row = self._current_rule_row()
        if row < 0:
            dialogs.show_info("Delete Rule", "Select a rule first.", parent=self)
            return
        del self.rules[row]
        self._persist()
        self._refresh_rules()

    # -- run -------------------------------------------------------------
    def _run_drc(self):
        if self.app is None:
            dialogs.show_info("Run DRC", "This DRC window isn't attached to a layout window.",
                                 parent=self)
            return
        if not self.rules:
            dialogs.show_info("Run DRC", "Add at least one rule first.", parent=self)
            return
        error_layer = None
        if self.mark_var.get():
            error_layer = _parse_layer_choice(self.error_layer_var.get())
            if error_layer is None:
                dialogs.show_info(
                    "Run DRC",
                    "Pick a layer to mark violations on, or uncheck "
                    "'Mark violations on layer'.", parent=self)
                return
        try:
            self.violations = self.app.session.run_drc(self.rules, error_layer=error_layer)
        except LayoutError as e:
            dialogs.show_error("Run DRC", str(e), parent=self)
            return
        self.viol_table.delete(*self.viol_table.get_children())
        for i, v in enumerate(self.violations):
            self.viol_table.insert("", "end", iid=str(i), values=(
                v.rule.name or v.rule.kind, v.cell_name, self._violation_message(v)),
                tags=self._row_tag(self.viol_table, v.rule.color))
        if error_layer is not None:
            self.app.refresh_all()
        self._put_markers()
        if self.violations:
            self.status_var.set(f"DRC: {len(self.violations)} violation(s) found -- "
                                "click one to zoom to it")
            self.viol_table.selection_set("0")
            self.viol_table.focus("0")
        else:
            self.status_var.set("DRC: no violations found")

    # -- showing violations on the layout ----------------------------------
    #: smallest area (um) a violation is zoomed to, so a tiny one has context
    SHOW_MIN_UM = 1500.0

    def _canvas(self):
        return getattr(self.app, "canvas", None) if self.app is not None else None

    def _marker(self, k, active=False):
        v = self.violations[k]
        x0, y0, x1, y1 = v.bbox()
        m = {"x": (x0 + x1) / 2.0, "y": (y0 + y1) / 2.0, "kind": "open",
             "color": v.rule.color or None, "points": list(v.points)}
        if active:
            m["active"] = True
            m["label"] = f"{k + 1}/{len(self.violations)}  {self._violation_message(v)}"
        return m

    def _put_markers(self, active=None):
        """Every violation in the shown cell drawn on the layout (its
        outline in its rule's colour); ``active`` (an index) the picked one."""
        cv = self._canvas()
        if cv is None:
            return
        if not self.violations:
            cv.clear_issue_markers()
            return
        cell = (self.violations[active].cell_name if active is not None
                else getattr(cv, "cell_name", None))
        ms = [self._marker(k, active=(k == active)) for k, v in enumerate(self.violations)
              if v.cell_name == cell]
        cv.set_issue_markers(ms, cell_name=cell)

    def _show_selected(self, zoom=True):
        sel = self.viol_table.selection()
        if not sel:
            return
        k = int(sel[0])
        if not (0 <= k < len(self.violations)):
            return
        v = self.violations[k]
        cv = self._canvas()
        if cv is None:
            return
        if getattr(cv, "cell_name", None) != v.cell_name:
            # the violation is in another cell: show that cell
            try:
                self.app.session.use_cell(v.cell_name)
                cv.set_cell(v.cell_name)
                if hasattr(self.app, "cell_var"):
                    self.app.cell_var.set(v.cell_name)
            except Exception:
                pass
        self._put_markers(active=k)
        x0, y0, x1, y1 = v.bbox()
        if zoom:
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            half = max(x1 - x0, y1 - y0, self.SHOW_MIN_UM) * 0.75
            cv.zoom_to_window(cx - half, cy - half, cx + half, cy + half)
        self.status_var.set(f"Violation {k + 1} of {len(self.violations)}: "
                            f"{self._violation_message(v)}  (in {v.cell_name}, at "
                            f"{(x0 + x1) / 2000.0:.3f}, {(y0 + y1) / 2000.0:.3f} mm)")

    def _step(self, d):
        if not self.violations:
            return
        sel = self.viol_table.selection()
        k = (int(sel[0]) + d) % len(self.violations) if sel else 0
        self.viol_table.selection_set(str(k))
        self.viol_table.focus(str(k))
        self.viol_table.see(str(k))

    def _show_all(self):
        cv = self._canvas()
        if cv is None:
            return
        self.viol_table.selection_remove(*self.viol_table.selection())
        self._put_markers()
        cv.fit_view()

    def _clear_markers(self):
        cv = self._canvas()
        if cv is not None:
            cv.clear_issue_markers()
            cv.redraw()

    def _on_destroy(self, event):
        if event.widget is self:
            try:
                self._clear_markers()
            except Exception:
                pass

    def _violation_message(self, v):
        """GUI-facing version of DrcViolation.message: the underlying
        DrcRule.label (hlayout.core.drc) reports its value in DBU, which
        is correct for the scripting API's own text output, but the GUI
        shows every size in mm -- so rebuild the same message here with
        the value converted rather than changing the shared core label."""
        rule = v.rule
        if rule.kind in BOND_KINDS or rule.kind in ("EDGE_CLEARANCE", "SCHEMATIC"):
            return v.message            # already in mm / degrees, with the measured value
        display_value = _value_to_display(rule.kind, rule.value)
        unit = _unit(rule.kind)
        if rule.kind in TWO_LAYER_KINDS:
            base = f"{rule.kind}(layer {rule.layer_a}, layer {rule.layer_b}) >= {display_value:g} {unit}"
        else:
            base = f"{rule.kind}(layer {rule.layer_a}) >= {display_value:g} {unit}"
        return f"{rule.name}: {base}" if rule.name else base

    def _about(self):
        dialogs.show_info(
            "About",
            "Design Rule Check (DRC)\n\n"
            "MIN_WIDTH / MIN_AREA / MIN_SPACE -- single-layer checks.\n"
            "MIN_SPACE_BETWEEN / MIN_ENCLOSURE -- between two layers.\n"
            "EDGE_CLEARANCE -- a conductor (Layer A) at least Value mm in from "
            "the substrate (Layer B) edge.\n"
            "BOND_MIN_LENGTH / BOND_MAX_LENGTH -- wire-bond span on the bond layer.\n"
            "BOND_MAX_ANGLE -- how far a wire leaves a die pad off the die-edge "
            "normal (degrees). Add Bond Rules fills these in from Setup > Wire "
            "Bond Rules....\n\n"
            "Every check descends into placed cell instances (Srefs), so "
            "a design built out of placed cells (resistors, vias, ...) "
            "is checked, not just the current cell's own directly-drawn "
            "shapes.\n\n"
            "Rules are saved into this design's technology file "
            "(Setup > Save Technology File...).",
            parent=self,
        )


def open_drc_window(app):
    """Tools > DRC... . Reuses a single window per App instance --
    calling this again while one is already open just brings it to the
    front, instead of stacking up duplicates."""
    win = getattr(app, "_drc_window", None)
    if win is not None and win.winfo_exists():
        win.lift()
        win.focus_set()
        return win
    win = DrcWindow(app, app.session.library, app=app)
    app._drc_window = win
    return win

# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""LayoutCanvas: a Tkinter Canvas that draws one cell of a Library,
with pan/zoom, a major/minor dot grid, and per-layer colour + stipple.
"""

import copy
import math
import tkinter as tk
from tkinter import font as tkfont
from tkinter import simpledialog, ttk

from ..core.errors import CellError, GeometryError
from ..core.maskops import layer_to_shapely, shapely_to_polygons
from ..core.shapes import (ARef, CIRCLE_SEGMENT_CHOICES, MAX_PATH_POINTS, MAX_POLY_POINTS, Path,
                           PathCap, Polygon, Rectangle, SRef, Text)
from ..core.units import DBU_MM, dbu_to_mm, mm_to_dbu
from . import dialogs
from ..core.hierarchy import sref_transform
from ..core.refdes import is_connector_refdes, refdes_pin1_offset
from .layer_util import layer_label as _layer_label
from ..io.techfile import dielectric_layer_number, load_bond_rules, load_refdes_annotation_layer

# Bitmaps used to approximate the 9 stipple/fill patterns on a Tk canvas.
# Index 0 ("solid") is drawn as a plain filled polygon (no stipple).
_STIPPLE_BITMAPS = {
    1: "gray12",
    2: "gray25",
    3: "gray50",
    4: "gray50",
    5: "gray75",
    6: "gray25",
    7: "gray12",
    8: "gray25",
}


#: how much of a layer's colour a stipple pattern shows -- for drawing it as a
#: solid blend instead (View > Solid Layer Fills)
_STIPPLE_DENSITY = {"gray12": 0.30, "gray25": 0.45, "gray50": 0.60, "gray75": 0.80}


class LayoutCanvas(tk.Canvas):
    """Renders a single Cell from a Library. Coordinates are DBU; the
    canvas keeps its own pixel-per-DBU scale and pan offset."""

    #: View > Solid Layer Fills: draw each stippled layer as a solid colour
    #: (the layer colour blended into the background by the pattern's
    #: density). Tk on Windows repaints a stipple from the corner of whatever
    #: patch it is redrawing, not the canvas origin, so after a partial
    #: repaint a small pad can come out (nearly) empty until a full redraw;
    #: a solid fill can't. Default on for Windows (App sets it).
    solid_fills = False
    _blend_cache = None

    def _blend(self, color, stipple):
        """``color`` mixed into the canvas background as densely as the
        stipple ``stipple`` would show it."""
        key = (color, stipple)
        cache = self._blend_cache
        if cache is None:
            cache = self._blend_cache = {}
        if key in cache:
            return cache[key]
        try:
            r, g, b = (v // 257 for v in self.winfo_rgb(color))
            br, bg, bb = (v // 257 for v in self.winfo_rgb(self.cget("bg") or "#1e1e1e"))
            a = _STIPPLE_DENSITY.get(stipple, 0.5)
            out = "#%02x%02x%02x" % (round(br + (r - br) * a), round(bg + (g - bg) * a),
                                     round(bb + (b - bb) * a))
        except tk.TclError:
            out = color
        cache[key] = out
        return out

    GRID_MINOR_DBU = mm_to_dbu(0.1)   # 0.1 mm, in DBU (DBU-size independent)
    GRID_MAJOR_EVERY = 10  # every 10 minor lines -> 1 mm

    # Grid dot size, in screen pixels of radius around the exact grid
    # point (a (2r+1) x (2r+1) square blob) -- see _draw_grid_raster().
    # Bumped up from 1px/single-pixel so dots actually read as dots at
    # normal zoom, not a barely-visible speck.
    GRID_MINOR_DOT_R = 1  # -> 3x3 px
    GRID_MAJOR_DOT_R = 2  # -> 5x5 px

    # Default view scale, expressed as pixels-per-mm rather than a raw
    # pixels-per-DBU number, so it stays sensible regardless of how
    # fine DBU itself is.
    PX_PER_MM_DEFAULT = 20.0

    # A selected shape/cell-instance is redrawn in this colour (instead
    # of its layer's own colour, and without stipple) so it's
    # unambiguous which object is about to be moved or rotated -- see
    # move_selected()/rotate_selected() and _draw_shape().
    SELECTED_COLOR = "#ffffff"

    def __init__(self, master, library, on_status=None, **kwargs):
        kwargs.setdefault("bg", "#1e1e1e")
        kwargs.setdefault("cursor", "crosshair")
        super().__init__(master, **kwargs)
        self.library = library
        self.cell_name = library.top_cell_name
        self.on_status = on_status or (lambda msg: None)
        # Netlist/check issue markers (see set_issue_markers()): drawn on
        # top of everything by every redraw() while the canvas shows the
        # cell they were found in, until clear_issue_markers().
        self.issue_markers = []
        self.issue_marker_cell = None

        self.scale = self.PX_PER_MM_DEFAULT * DBU_MM  # pixels per DBU
        self.offset_x = 0.0  # pixels
        self.offset_y = 0.0
        self.show_grid = True
        # Draw each numbered pad's pin string (Rectangle/Polygon .pin) at
        # its centre while editing the current cell's own shapes -- a
        # visual aid for the Edit > Number Pins... click-to-increment
        # tool and for checking an imported footprint. View > Show Pin
        # Numbers toggles it; see _draw_cell() and toggle_pin_numbers().
        self.show_pin_numbers = True
        # Current minor-grid spacing, in DBU -- an instance attribute (not
        # just the GRID_MINOR_DBU class default) so it can be changed at
        # runtime via set_grid_spacing() (see Setup > Grid Spacing... and
        # the GRID command). Also doubles as the default snap-to-grid
        # pitch (self.snap_dbu below) -- the drawn grid and the snap grid
        # are the same grid, matching how "grid" is understood in other
        # CAD tools, so changing one keeps the other in step unless the
        # user separately overrides self.snap_dbu.
        self.grid_dbu = self.GRID_MINOR_DBU

        self._pan_start = None
        self._font_cache = {}

        # --- interactive drawing state ---------------------------------
        self.draw_mode = "select"  # select | rect | poly | path | text | sref | aref | circle | zoomwin | route | measure | pin_number | cell_origin | auto_route | wire_bond | del_bond | del_via | hilite | move_bond | chip_pins
        # Create Cell from Selection: after the name is entered the tool
        # enters "cell_origin" mode -- the next canvas click is the point
        # that becomes the new cell's local (0, 0). The selection is
        # stashed here because switching draw mode clears it.
        self._pending_cell_name = None
        self._pending_cell_items = []
        self._pending_cell_replace = False
        self.current_layer = 0
        # --- Pin numbering tool (Edit > Number Pins...) -------------------
        # The pin number the NEXT click will stamp onto a Rectangle/Polygon
        # in the current cell; increments (numerically) after each click.
        # See increment_pin_str() and _pin_number_click().
        self.pin_number_next = "1"
        # How many pads THIS pass of the tool has stamped -- shown in the
        # status hint so a click's effect is never just "the number in the
        # hint silently changed" (see _pin_number_hint()/_pin_number_click()).
        self._pin_number_count = 0
        # show_pin_numbers as it was before Number Pins... forced it on (see
        # start_pin_numbering()) -- restored on exit (cancel_draw()) so the
        # tool never permanently changes a user's View > Show Pin Numbers
        # preference, it just guarantees a stamp is visible WHILE numbering.
        self._pin_number_prev_show = None
        self.path_width = 300  # DBU: 0.3 mm, matches the App's default
        self.path_cap = "round"
        self.circle_segments = 32  # one of CIRCLE_SEGMENT_CHOICES
        # --- two-layer Route tool (Create > Route (2-Layer)) -------------
        # Configured via Setup > Route Layers...; route_layer_a is where a
        # route starts, route_layer_b is what Space switches to (and back).
        self.route_layer_a = 0
        self.route_layer_b = 1
        # Which reusable via cell (see Create > Via Wizard.../scripting's
        # create_via_cell()) Space places at the switch point -- an SRef
        # to this cell, not raw pad/dielectric-window shapes, so the via's
        # actual footprint (size, shape, dielectric window, anything else
        # the cell's own geometry carries) lives in one place: the cell
        # itself. Empty string means "not configured yet" -- see
        # App._on_route_via(), which refuses to drop a via and asks the
        # user to set one via Setup > Route Layers... first.
        self.route_via_cell = ""
        self._route_active_layer = self.route_layer_a
        # Optional callback(x, y, layer_a, layer_b, via_cell, segment=None),
        # fired when Space drops a via mid-route. When given, `segment`
        # is (layer, points, width, cap) for the path segment drawn so
        # far that should be committed *atomically with* the via as one
        # undo step -- wired by the app to wrap Session.path() +
        # Session.place_cell() in one session.batch(). Left as a no-op so
        # a bare LayoutCanvas (e.g. in a test) works without an
        # app/session wiring it up.
        self.on_route_via = lambda x, y, a, b, via_cell, segment=None: None
        # callback(a, b) -- fired by the Auto-Route two-click tool with
        # each endpoint being either a picked pad shape or a snapped
        # (x, y) DBU point. No-op so a bare LayoutCanvas still works.
        self.on_auto_route = lambda a, b: None
        self._auto_route_a = None
        # Chip Wizard pin placement (Create > Chip Wizard...): each click
        # drops one epoxy die-attach pad; on_chip_pin(point, pin_no) is
        # fired per click, on_chip_pins_done() after the last pin,
        # on_chip_pins_cancel() if Esc bails out first. No-ops so a bare
        # LayoutCanvas still works.
        self.on_chip_pin = lambda point, pin_no: None
        self.on_chip_pins_done = lambda: None
        self.on_chip_pins_cancel = lambda: None
        self._chip_pin_next = 0
        self._chip_pin_total = 0
        self.snap_enabled = True
        self.snap_dbu = self.grid_dbu  # snap to the current grid spacing by default
        # Orthogonal/45-degree routing constraint -- Polygon, Path and
        # Route (2-Layer) drawing (Setup > Orthogonal/45 Routing / the
        # "Ortho 45" toolbar checkbox). On by default: every new segment is
        # forced to horizontal, vertical, or a clean 45-degree diagonal
        # from the last point already placed, the way real traces are
        # actually routed (arbitrary angles are unusual on any process,
        # and clean 45s route/mitre corners better than a hard 90).
        # Only constrains NEW points going forward -- doesn't touch
        # points already placed. See _constrain_to_ortho()/
        # _next_draw_point().
        self.ortho_enabled = True
        self.on_commit = None  # callback(mode, layer, points, extra_dict)
        self.on_mode_status = lambda msg: None  # optional extra status callback
        # Optional callback(mode), fired by set_mode() every time
        # draw_mode changes -- including when set_mode() changes it
        # itself rather than being called from outside (e.g.
        # _finish_zoomwin() switching back to "select" once its
        # one-shot Zoom Window drag is done). Wired by the app to keep
        # the View > Zoom Window radiobutton/toolbar button in sync.
        self.on_draw_mode_changed = lambda mode: None
        # Optional callback() -> list[str]: names offered by the "Cell
        # Instance" draw tool's picker (_prompt_sref). Wired by the app to
        # include attached-library cells, not just ones already in the
        # current design -- see App._placeable_cell_names(). Falls back to
        # the current library only when unset (e.g. a bare LayoutCanvas in
        # a test, with no app/session wiring it up).
        self.on_list_cells = None
        self.on_edit = None  # optional callback(), fired after a select-mode move/edit/delete
        # optional callback([SRef]) -> [shape]: what moves with those parts
        # when they are dragged (a bare die's wire bonds, balls and bond
        # fingers -- App wires it to fanout.die_fanout)
        self.die_attachments = None
        self._die_attached = []
        # interactive placement: a just-placed part hangs on the cursor
        # until a click drops it (see start_carry)
        self._carry = None
        # Optional callback(), fired whenever the current selection
        # itself changes (a click, a window-select drag, Delete clearing
        # it, switching cell/mode) -- wired by the app to refresh a
        # live Properties panel. Distinct from on_edit, which only fires
        # after the *data* is mutated; on_select fires on every pick/
        # deselect too, even ones that don't change any geometry.
        self.on_select = lambda: None
        # Optional callback(), fired right before any select-mode edit
        # (drag-to-move, MOVE/ROTATE, Edit Selected..., Delete Selected)
        # actually mutates the data model -- wired by the app to
        # Session._checkpoint() so undo/redo cover mouse-driven edits
        # too, not just commands that go through Session's own methods.
        # Defaults to a no-op so a bare LayoutCanvas (e.g. in a test)
        # works without an app/session wiring it up.
        self.checkpoint = lambda: None
        self._pending_points = []
        self._last_mouse_dbu = (0, 0)
        # Set by continue_path() while extending an existing Path: the
        # shape _commit_path() should replace (rather than adding a
        # brand new one alongside it) once the extended point list is
        # finished. None for an ordinary from-scratch path draw.
        self._continue_target = None

        # --- selection / move / edit state -------------------------------
        self._item_to_shape = {}  # tk item id -> ("shape"|"sref", object), current cell only
        self.selected = None  # ("shape"|"sref", object) or ("vertex"|"edge", shape, ...) or None
        # Window/marquee (rubber-band) multi-selection: a list of
        # ("shape"|"sref", object) tuples, built by dragging a selection
        # rectangle over empty canvas -- see _select_click/_finish_marquee.
        # Mutually exclusive with self.selected: exactly one of the two
        # is ever populated at a time.
        self.selected_multi = []
        self._drag_start_mouse = None
        self._drag_snapshot = None
        # A drag can fire many _on_drag_motion mutations per mouse
        # gesture; only the first one should push an undo checkpoint
        # (the "before the drag started" state), not every intermediate
        # mutation. Reset whenever a new drag begins (_select_click).
        self._drag_checkpointed = False
        # Marquee-select state: set while dragging a selection rectangle
        # over empty canvas in Select mode.
        self._marquee_start_mouse = None
        self.MARQUEE_MIN_PX = 3
        # Zoom Window state: set (to a pixel coordinate) while dragging
        # a zoom-to-this-area box in "zoomwin" mode -- see _on_click/
        # _on_drag_motion/_on_release's "zoomwin" branches and
        # _finish_zoomwin()/zoom_to_window().
        self._zoomwin_start = None
        # Group-drag state: set while dragging a shape/sref that is
        # already part of self.selected_multi, so the whole group moves
        # together instead of just the one clicked.
        self._group_drag = False
        self._group_snapshot = None

        # Coalesces rapid successive redraw requests (many mouse-motion
        # events during a pan or a shape/vertex/edge drag) into a single
        # full redraw per Tk idle cycle -- see _schedule_redraw().
        self._redraw_scheduled = False

        # Handlers go through lambdas so they are looked up at event time:
        # a method patched on the class (hot reload) takes effect at once.
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-2>", lambda e: self._pan_start_evt(e))
        self.bind("<B2-Motion>", lambda e: self._pan_move_evt(e))
        self.bind("<ButtonRelease-2>", lambda e: self._pan_end_evt(e))
        self.bind("<ButtonPress-3>", lambda e: self._pan_start_evt(e))
        self.bind("<B3-Motion>", lambda e: self._pan_move_evt(e))
        self.bind("<ButtonRelease-3>", lambda e: self._pan_end_evt(e))
        self.bind("<MouseWheel>", lambda e: self._on_wheel(e))      # Windows / macOS
        self.bind("<Button-4>", lambda e: self.zoom(1.1, e.x, e.y))   # Linux
        self.bind("<Button-5>", lambda e: self.zoom(1 / 1.1, e.x, e.y))
        self.bind("<Motion>", lambda e: self._on_motion(e))
        self.bind("<Button-1>", lambda e: self._on_click(e))
        self.bind("<B1-Motion>", lambda e: self._on_drag_motion(e))
        self.bind("<ButtonRelease-1>", lambda e: self._on_release(e))
        self.bind("<Double-Button-1>", lambda e: self._on_double_click(e))
        self.bind("<Escape>", lambda e: self.cancel_draw())
        self.bind("<Return>", lambda e: self.finish_draw())
        self.bind("<BackSpace>", lambda e: self._undo_point())
        self.bind("<space>", lambda e: self._route_drop_via(e))
        self.bind("<Delete>", lambda e: self.delete_selected())
        # R: rotate the selection 90 deg CCW, repeatable -- the quick
        # equivalent of Edit > Rotate 90 deg (no dialog). Bound on the
        # canvas so it only fires when the canvas has focus, never while
        # typing in the command bar.
        self.bind("<r>", lambda e: self.rotate_selected(90))
        self.bind("<R>", lambda e: self.rotate_selected(90))
        # M: mirror the part being placed (interactive placement only)
        self.bind("<m>", lambda e: self.carry_mirror())
        self.bind("<M>", lambda e: self.carry_mirror())
        # P: the Pan tool (left-drag pans); Ctrl+arrows step the view a
        # quarter of a screen. Canvas-only, like R, so typing elsewhere
        # is unaffected. Middle/right-drag still pans in any tool.
        self.bind("<p>", lambda e: self._request_mode("pan"))
        self.bind("<P>", lambda e: self._request_mode("pan"))
        self.bind("<Control-Left>", lambda e: self.pan_step("left"))
        self.bind("<Control-Right>", lambda e: self.pan_step("right"))
        self.bind("<Control-Up>", lambda e: self.pan_step("up"))
        self.bind("<Control-Down>", lambda e: self.pan_step("down"))
        # Arrow keys: nudge the current selection by one grid unit (see
        # nudge_selected()) -- DBU y is up, so Up/Down add/subtract
        # grid_dbu from y and Left/Right subtract/add it from x (see
        # to_px()'s "y flips: DBU up = screen up"). Bound on the canvas
        # so they only fire when it has focus, never while typing
        # elsewhere (the command bar, a dialog field, ...).
        self.bind("<Up>", lambda e: self.nudge_selected(0, self.grid_dbu))
        self.bind("<Down>", lambda e: self.nudge_selected(0, -self.grid_dbu))
        self.bind("<Left>", lambda e: self.nudge_selected(-self.grid_dbu, 0))
        self.bind("<Right>", lambda e: self.nudge_selected(self.grid_dbu, 0))
        self.focus_set()

    # --- coordinate transforms -----------------------------------------
    def to_px(self, x_dbu, y_dbu):
        px = x_dbu * self.scale + self.offset_x
        py = -y_dbu * self.scale + self.offset_y  # y flips: DBU up = screen up
        return px, py

    def to_dbu(self, px, py):
        x = (px - self.offset_x) / self.scale
        y = -(py - self.offset_y) / self.scale
        return x, y

    # --- view commands ----------------------------------------------------
    def set_cell(self, name):
        self.cell_name = name
        self.selected = None
        self.selected_multi = []
        self.redraw()
        self.on_select()

    def zoom(self, factor, anchor_px=None, anchor_py=None):
        if anchor_px is None:
            anchor_px = self.winfo_width() / 2
            anchor_py = self.winfo_height() / 2
        before = self.to_dbu(anchor_px, anchor_py)
        self.scale *= factor
        self.scale = max(0.001, min(self.scale, 5000))
        after_px, after_py = self.to_px(*before)
        self.offset_x += anchor_px - after_px
        self.offset_y += anchor_py - after_py
        self.redraw()

    def zoom_in(self):
        self.zoom(1.25)

    def zoom_out(self):
        self.zoom(0.8)

    def _cell_bbox_safe(self, name):
        """library.cell_bbox() but never raises: a design that somehow
        contains a cyclic cell reference must still open and redraw so
        the user can find and break it, rather than crashing every
        redraw with 'Unexpected Error'. Returns None on a cycle."""
        try:
            return self.library.cell_bbox(name)
        except CellError:
            return None

    def fit_view(self, padding=0.08):
        box = self._cell_bbox_safe(self.cell_name) if self.cell_name else None
        w = max(self.winfo_width(), 1)
        h = max(self.winfo_height(), 1)
        if box is None:
            self.scale = self.PX_PER_MM_DEFAULT * DBU_MM
            self.offset_x, self.offset_y = w / 2, h / 2
            self.redraw()
            return
        self._fit_to_box(box, padding=padding)

    def zoom_to_window(self, x1, y1, x2, y2, padding=0.04):
        """Zoom/pan so the DBU-space rectangle (x1,y1)-(x2,y2) fills the
        view -- the Zoom Window tool's operation (drag a box around the
        area you want to see; see "zoomwin" mode / _finish_zoomwin()),
        also usable directly for an exact/scripted view via the ZOOM
        WINDOW command or Session-level code. A smaller default padding
        than fit_view()'s: the box was drawn deliberately around the
        area of interest, so it should fill the view closely rather
        than leaving fit_view()'s more generous margin."""
        self._fit_to_box((x1, y1, x2, y2), padding=padding)

    def _fit_to_box(self, box, padding):
        """Shared math behind fit_view()/zoom_to_window(): set scale/
        offset so the DBU-space box (x1,y1,x2,y2) fills the current
        viewport, with `padding` as the fraction of the viewport left
        as margin on each axis."""
        w = max(self.winfo_width(), 1)
        h = max(self.winfo_height(), 1)
        x1, y1, x2, y2 = box
        bw, bh = max(x2 - x1, 1), max(y2 - y1, 1)
        sx = (w * (1 - padding)) / bw
        sy = (h * (1 - padding)) / bh
        self.scale = max(0.001, min(sx, sy))
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        self.offset_x = w / 2 - cx * self.scale
        self.offset_y = h / 2 + cy * self.scale
        self.redraw()

    def toggle_grid(self):
        self.show_grid = not self.show_grid
        self.redraw()

    # --- panning (View > Pan, PAN command) -------------------------------
    #: fraction of the visible width/height one pan_step() moves the view
    PAN_STEP_FRACTION = 0.25

    def view_center(self):
        """(x, y) DBU at the centre of the visible area."""
        w = max(self.winfo_width(), 1)
        h = max(self.winfo_height(), 1)
        return self.to_dbu(w / 2, h / 2)

    def pan_by(self, dx_dbu, dy_dbu):
        """Move the VIEW by (dx, dy) DBU -- positive dx looks further
        right, positive dy further up (the design appears to move the
        other way). Scale is unchanged."""
        self.offset_x -= dx_dbu * self.scale
        self.offset_y += dy_dbu * self.scale
        self.redraw()

    def pan_to(self, x_dbu, y_dbu):
        """Centre the view on (x, y) DBU without changing the zoom."""
        cx, cy = self.view_center()
        self.pan_by(x_dbu - cx, y_dbu - cy)

    def pan_step(self, direction, fraction=None):
        """Step the view left/right/up/down by `fraction` (default
        PAN_STEP_FRACTION) of the visible width or height."""
        f = self.PAN_STEP_FRACTION if fraction is None else float(fraction)
        w = max(self.winfo_width(), 1) / self.scale
        h = max(self.winfo_height(), 1) / self.scale
        d = direction.lower()
        if d == "left":
            self.pan_by(-w * f, 0)
        elif d == "right":
            self.pan_by(w * f, 0)
        elif d == "up":
            self.pan_by(0, h * f)
        elif d == "down":
            self.pan_by(0, -h * f)
        else:
            raise ValueError(f"pan direction must be left/right/up/down, got {direction!r}")

    def _request_mode(self, mode):
        """A canvas key asking for a tool: go through the App's mode
        picker when there is one (so the menu radio buttons follow),
        else switch directly."""
        picker = getattr(self, "on_request_mode", None)
        if picker:
            picker(mode)
        else:
            self.set_mode(mode)

    def toggle_pin_numbers(self):
        self.show_pin_numbers = not self.show_pin_numbers
        self.redraw()

    def set_grid_spacing(self, dbu, sync_snap=True):
        """Change the minor grid line spacing (in DBU) -- see Setup >
        Grid Spacing... and the GRID <spacing> command. Raises
        GeometryError if dbu isn't positive. By default also updates
        snap_dbu to match (see the grid_dbu docstring in __init__ for
        why the drawn grid and the snap grid default to being the same
        setting); pass sync_snap=False to change only the drawn grid
        and leave an independently-set snap spacing alone."""
        dbu = int(round(dbu))
        if dbu <= 0:
            raise GeometryError("grid spacing must be positive")
        self.grid_dbu = dbu
        if sync_snap:
            self.snap_dbu = dbu
        self.redraw()

    # --- interactive drawing: mode control -------------------------------
    #: view tools that may be used in the middle of Interactive Route: it is
    #: suspended, not left, and comes back as it was when they finish
    VIEW_MODES = ("zoomwin", "pan")
    _resume_iroute = False

    def _view_mode_switch(self, mode):
        self.draw_mode = mode
        self._pan_start = None
        self._zoomwin_start = None
        self.delete("zoomwin_box")
        self.configure(cursor="fleur" if mode == "pan" else "crosshair")
        self.redraw()
        self.on_mode_status(self._mode_hint())
        self.on_draw_mode_changed(mode)

    def set_mode(self, mode):
        """Switch the active drawing tool: select, rect, poly, path, text, sref, aref, zoomwin, route, wire_bond, iroute."""
        if mode in self.VIEW_MODES and self.iroute_tool is not None and \
                (self.draw_mode == "iroute" or self._resume_iroute):
            # Zoom Window / Pan from Interactive Route: suspend it, keep its
            # pick, preview, marks and panel
            self._resume_iroute = True
            self._view_mode_switch(mode)
            return
        if mode == "iroute" and self._resume_iroute:
            self._resume_iroute = False         # back from a view tool, as it was
            self._view_mode_switch("iroute")
            return
        if self._resume_iroute and self.iroute_tool is not None:
            self._resume_iroute = False         # another tool: Interactive Route ends
            self.iroute_tool.deactivate()
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            self.iroute_tool.deactivate()       # leaving Interactive Route
            self.draw_mode = "select"
        self.cancel_draw()
        self._end_reroute()
        if mode != "select":
            self.selected = None
            self.selected_multi = []
        if mode == "route":
            self._route_active_layer = self.route_layer_a
        self.draw_mode = mode
        if mode == "iroute" and self.iroute_tool is not None:
            self.iroute_tool.activate()
        self.configure(cursor="fleur" if mode == "pan" else "crosshair")
        self._pan_start = None
        self.redraw()
        self.on_mode_status(self._mode_hint())
        self.on_select()
        # Lets an external mode-picker (View > Zoom Window's radiobutton
        # in the toolbar/menu) stay in sync when THIS method changes the
        # mode on its own -- specifically _finish_zoomwin() switching
        # back to "select" once the drawn window has been zoomed to, a
        # one-shot tool like the marquee-select drag it's modelled on.
        self.on_draw_mode_changed(mode)

    def continue_path(self):
        """Edit > Continue Path: re-enter Path drawing pre-seeded with an
        existing Path shape's own points, so you can click to add more
        points onto its end instead of only ever starting a brand new
        path. Works on a selected Path, or a vertex or edge of one (a
        click on a track usually grabs an edge); not on a window-selected
        group -- returns False and does nothing otherwise. It carries on
        from whichever END of the path is nearer the grabbed vertex, or
        the last pointer position: an end that is the path's start is
        continued from there (the points are reversed).

        The original shape is left untouched until the extended path
        is actually finished (double-click/Enter, see _commit_path()),
        so Esc still cleanly cancels back to nothing having changed --
        cancel_draw() just drops the pending points and the
        _continue_target reference below."""
        if self.selected is None or self.selected[0] not in ("shape", "edge", "vertex"):
            return False
        kind, shape = self.selected[0], self.selected[1]
        if not isinstance(shape, Path) or len(shape.points) < 2:
            return False
        pts = list(shape.points)
        if kind == "vertex":
            ref = pts[self.selected[2]]
        else:
            ref = getattr(self, "_select_click_dbu", None) or pts[-1]
        d = lambda p: (p[0] - ref[0]) ** 2 + (p[1] - ref[1]) ** 2
        if d(pts[0]) < d(pts[-1]):
            pts.reverse()              # carry on from the path's start
        self.set_mode("path")
        self._pending_points = pts
        self._continue_target = shape
        self._update_preview(*self._last_mouse_dbu)
        self.on_mode_status(
            f"Continue Path: click to add more points, double-click/Enter to finish "
            f"({len(self._pending_points)} existing point(s) loaded, layer {shape.layer})"
        )
        return True

    def _mode_hint(self):
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            return self.iroute_tool.hint()
        hints = {
            "select": "Select: click a shape to select it, drag to move, "
                      "double-click to edit, Delete to remove -- or drag "
                      "a box over empty space to window-select multiple",
            "zoomwin": "Zoom Window: drag a box around the area you want to see",
            "pan": "Pan: drag to move the view (Ctrl+arrows step it; middle/right-drag "
                   "pans in any tool) -- Esc or another tool to stop",
            "rect": "Rectangle: click first corner, then the opposite corner",
            "poly": "Polygon: click each vertex, double-click/Enter to finish (Esc cancels, Backspace/Undo drops the last point); a square edge shows the guide line through the first vertex -- stop on its ring to close square",
            "path": "Path: click each point, double-click/Enter to finish (Esc cancels, Backspace/Undo drops the last point)",
            "text": "Text: click the insertion point, then fill in the text",
            "sref": "Cell instance: click the placement point, then choose the cell "
                    "(placed unrotated -- rotate afterwards with R / Rotate)",
            "aref": "Array instance: click the placement point, then choose the cell "
                    "and array parameters",
            "circle": "Circle: click the center, then click a point on the edge to set the radius",
            "route": self._route_hint(),
            "measure": "Measure: click a start point, then click a second point -- "
                       "the distance between them is shown on the canvas and in the status bar",
            "pin_number": self._pin_number_hint(),
            "cell_origin": self._cell_origin_hint(),
            "wire_bond": self._wire_bond_hint(),
            "del_bond": self._del_bond_hint(),
            "del_via": self._del_via_hint(),
            "ripup": self._ripup_hint(),
            "xover2": self._xover_hint("xover2"),
            "xbond": self._xover_hint("xbond"),
            "del_xover": ("Delete Crossover / Jumper: click a 2nd-conductor bridge or a "
                          "jumper's bond wire -- it goes with its contacts / lands (and "
                          "dielectric strip); the connection is an SLI again. Stays armed; "
                          "Esc stops"),
            "hilite": ("Highlight Net: click a pad or trace -- every pad and track "
                       "on its net is highlighted (layers connect only through via "
                       "windows). Click another to switch; Esc stops"),
            "move_bond": self._move_bond_hint(),
            "move_sli": self._move_sli_hint(),
            "move_finger": self._move_finger_hint(),
            "resize_res": self._resize_res_hint(),
            "auto_route": self._auto_route_hint(),
            "chip_pins": self._chip_pins_hint(),
        }
        return hints.get(self.draw_mode, "")

    def _auto_route_hint(self):
        if self._auto_route_a is None:
            return ("Auto-Route: click the FIRST pin (a pad, or any point). "
                    "Esc stops.")
        return ("Auto-Route: first pin set -- now click the SECOND pin. A clear "
                "trace is routed between them on the 1st routing conductor, "
                "around other metal on that layer, at the current grid/path "
                "width. Esc stops.")

    def _wire_bond_hint(self):
        return ("Wire Bond: click the first pad, then the second -- an O------O "
                "bond wire is drawn on the bond layer (Setup > Wire Bond "
                "Rules...). Bonds can't cross and must be within min/max "
                "length; Esc cancels the current one")

    def _xover_hint(self, mode):
        what = ("2nd Conductor Crossover" if mode == "xover2" else "Wire Bond Jumper")
        over = ("a COND2 bridge over a dielectric strip (vias with a full sheet)"
                if mode == "xover2" else "a wire bond between two lands")
        if self._pending_points:
            return (f"{what}: now click the same net's track on the other side of what it "
                    f"has to cross -- the track between is replaced by {over} "
                    "(Esc cancels)")
        return (f"{what}: click a track on one side of the track it has to cross, then "
                "the same net on the other side. Stays armed; Esc stops")

    def _del_bond_hint(self):
        return ("Delete Wire Bond: click on (or near) a bond wire to remove it "
                "-- connector and both end discs. Stays armed; Esc stops")

    def _del_via_hint(self):
        return ("Delete Via: click on a via to remove it -- its pads on both "
                "conductor layers and the dielectric window. Tracks are left. "
                "Stays armed; Esc stops")

    def _move_bond_hint(self):
        if not self._pending_points:
            return ("Move Wire Bond: click near the END of a bond wire you want "
                    "to move (the closer end is picked), then click where that "
                    "end should go -- the other end stays. Esc stops")
        return ("Move Wire Bond: end grabbed -- now click its new position. The "
                "new span must stay within min/max and the bond still can't "
                "cross another. Esc stops")

    def _move_finger_hint(self):
        if not self._pending_points:
            return ("Move Bond Finger: click the bond finger (or jumper land) to "
                    "move -- hover a wire to see its length, loop and angle. Esc stops")
        return ("Move Bond Finger: finger picked -- move to the new spot (its wires "
                "follow, red = breaks a bond rule) and click. Esc stops")

    def _resize_res_hint(self):
        if not self._pending_points:
            return ("Resize Resistor: click a printed resistor, then move along its "
                    "length -- the value updates live -- and click. Esc stops")
        return ("Resize Resistor: move to set the new body length (the value updates "
                "live), click to apply. Esc stops")

    def _cell_origin_hint(self):
        return (f"Create Cell {self._pending_cell_name!r}: click the point to use as "
                f"the cell's origin -- it becomes local (0, 0); Esc cancels")

    def _ripup_hint(self):
        if self._pending_points:
            return ("Rip Up and Reroute: now click the second point on the same net -- "
                    "the track between the two is ripped up and routing starts from the "
                    "first (Esc cancels)")
        return ("Rip Up and Reroute: click a point on a track, then a second point on the "
                "same net -- the track between them is ripped up and you route it again")

    #: Rip Up and Reroute: the loose end the new route has to reach, and
    #: whether the net's SLI was picked out for it (dropped again when the
    #: reroute ends -- route finished or another tool chosen)
    _reroute_target = None
    #: the Interactive Route tool (gui.iroute_tool.IRouteTool), set by the App
    iroute_tool = None
    _reroute_focus = False

    def _end_reroute(self):
        self._reroute_target = None
        if self._reroute_focus:
            self._reroute_focus = False
            self.sli_focus = None

    def start_reroute(self, a, b, layer, net=None):
        """After a rip-up: Route mode, already started at ``a`` on
        ``layer``, with ``b`` -- the other cut end -- ringed as the target
        and the net's SLI picked out (see focus_sli_net)."""
        self.set_mode("route")
        if layer in (self.route_layer_a, self.route_layer_b):
            self._route_active_layer = layer
        self._pending_points = [(int(round(a[0])), int(round(a[1])))]
        self._reroute_target = (b[0], b[1])
        if net:
            self._reroute_focus = self.sli_focus is None or self.sli_focus == net
            self.sli_focus = net
            self.show_sli = True
        self.redraw()
        self._update_preview(*self._pending_points[0])
        self.on_mode_status(self._route_hint())

    def _draw_reroute_target(self):
        t = self._reroute_target
        if t is None or self.draw_mode != "route":
            return
        px, py = self.to_px(*t)
        r = self.SLI_FOCUS_RING_PX + 3
        self.create_oval(px - r, py - r, px + r, py + r, outline=self.SLI_FOCUS_COLOR,
                         width=2, dash=(3, 2), tags="reroute_target")

    def _route_hint(self):
        layer = self._route_active_layer
        if self._reroute_target is not None:
            tx, ty = self._reroute_target
            return (f"Reroute on layer {layer} to the ringed end at ({tx / 1000:.3f}, "
                    f"{ty / 1000:.3f}) mm: click points, Space drops a via and switches "
                    f"layer, double-click/Enter finishes, Esc cancels")
        return (f"Route (2-layer): routing on layer {layer}. Click points; "
                f"Space drops a via and switches conductor layer; "
                f"double-click/Enter finishes; Esc cancels the current segment "
                f"(configure layers/via in Setup > Route Layers...)")

    def cancel_draw(self):
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            # Esc drops the preview / running route first; with nothing to
            # drop it leaves Interactive Route for Select
            if self.iroute_tool.escape():
                return
            self.iroute_tool.deactivate()
            self.draw_mode = "select"
            self.redraw()
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
            return
        if self._resume_iroute and self.draw_mode in self.VIEW_MODES:
            self.set_mode("iroute")             # Esc out of Zoom Window / Pan: back to it
            return
        if self._carry is not None:
            self._finish_carry(False)
        self._pending_points = []
        self._continue_target = None
        self.delete("preview")
        self.delete("zoomwin_box")
        self.delete("measure_result")
        self._zoomwin_start = None
        if self.draw_mode == "route":
            self._route_active_layer = self.route_layer_a
        if self.draw_mode == "pan":
            # Esc leaves the Pan tool for Select (direct, not via
            # set_mode(), which itself calls cancel_draw()).
            self._pan_start = None
            self.draw_mode = "select"
            self.configure(cursor="crosshair")
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
        if self.draw_mode == "pin_number":
            # Esc stops the pin-numbering tool and drops back to Select,
            # same as any other one-shot/modal tool (Zoom Window, ...).
            # Done directly here rather than via set_mode() (which itself
            # calls cancel_draw()) to avoid recursing.
            count = self._pin_number_count
            if self._pin_number_prev_show is not None:
                self.show_pin_numbers = self._pin_number_prev_show
                self._pin_number_prev_show = None
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = []
            self.redraw()
            self.on_mode_status(
                f"Number Pins: done -- {count} pad(s) stamped this pass." if count
                else "Number Pins: cancelled -- no pads were stamped.")
            self.on_draw_mode_changed("select")
        if self.draw_mode == "cell_origin":
            # Esc aborts Create Cell from Selection without making a cell,
            # and restores the selection it was going to wrap so the user
            # doesn't have to re-select. Same direct-exit trick as above.
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = list(self._pending_cell_items)
            self._pending_cell_name = None
            self._pending_cell_items = []
            self._pending_cell_replace = False
            self.redraw()
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
        if self.draw_mode == "auto_route":
            # Esc stops the two-click Auto-Route tool and returns to
            # Select, same as pin_number above.
            self._auto_route_a = None
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = []
            self.redraw()
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
        if self.draw_mode in ("del_bond", "del_via", "hilite", "move_bond", "move_sli",
                              "move_finger", "resize_res", "del_xover") or (
                self.draw_mode in ("xover2", "xbond") and not self._pending_points):
            # Esc stops the guided Delete/Move Wire Bond tools and returns
            # to Select, same as auto_route above.
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = []
            self.redraw()
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
        if self.draw_mode == "chip_pins":
            # Esc bails out of the Chip Wizard's pin-placement pass. The
            # half-built cell is left in the design (nothing is exported).
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = []
            self._chip_pin_next = 0
            self._chip_pin_total = 0
            self.redraw()
            self.on_mode_status(self._mode_hint())
            self.on_draw_mode_changed("select")
            # last -- so its "cancelled" status message stays on screen
            self.on_chip_pins_cancel()

    def start_pin_numbering(self, start: str = "1"):
        """Edit > Number Pins...: enter the click-to-increment pin-
        numbering tool. Each click on a Rectangle/Polygon in the
        current cell stamps `start` on it, then increments (see
        increment_pin_str()) for the next click. Re-clicking an
        already-numbered pad asks for confirmation before overwriting.
        Esc (cancel_draw()) exits back to Select.

        Forces View > Show Pin Numbers on for the duration (restored
        on exit) so every stamp is immediately visible on the canvas
        regardless of that toggle's prior state -- otherwise a
        successful click could look like nothing happened at all."""
        self.pin_number_next = (start or "1").strip() or "1"
        self._pin_number_count = 0
        self._pin_number_prev_show = self.show_pin_numbers
        self.show_pin_numbers = True
        self.set_mode("pin_number")

    def _pin_number_hint(self):
        return (f"Number Pins: click a pad to stamp pin {self.pin_number_next!r} "
                f"({self._pin_number_count} stamped so far) -- numbers auto-increment; "
                f"Esc stops")

    def _pin_number_click(self, e):
        item = self._pick_item_at(e.x, e.y)
        if item is None:
            self.on_mode_status(
                "Number Pins: nothing there -- click directly on a pad "
                "(Rectangle/Polygon shape, or a placed cell instance); Esc stops")
            return
        kind, shape = self._item_to_shape[item]
        is_pad_shape = kind == "shape" and isinstance(shape, (Rectangle, Polygon))
        is_instance = kind == "sref" and isinstance(shape, SRef)
        if not (is_pad_shape or is_instance):
            self.on_mode_status(
                "Number Pins: that's not a pad (a Rectangle, Polygon, or placed cell "
                "instance can take a pin number) -- try another shape; Esc stops")
            return
        if shape.pin and shape.pin != self.pin_number_next:
            if not dialogs.ask_yes_no(
                "Renumber pad?",
                f"This pad is already pin {shape.pin!r}. Reassign it to "
                f"{self.pin_number_next!r}?",
                parent=self,
            ):
                return
        self.checkpoint()
        stamped = self.pin_number_next
        shape.pin = self.pin_number_next
        self.pin_number_next = increment_pin_str(self.pin_number_next)
        self._pin_number_count += 1
        self.on_mode_status(f"Number Pins: stamped pin {stamped!r}. " + self._pin_number_hint())
        self._after_edit()

    def start_chip_pins(self, total: int, names=None):
        """Create > Chip Wizard...: after the body outline is placed,
        enter click-to-place-a-pin mode. Each click drops epoxy pad
        `_chip_pin_next` (via on_chip_pin) and advances; after pin
        `total` the cell is finished (on_chip_pins_done) and the tool
        exits to Select. Esc first (cancel_draw()) bails out
        (on_chip_pins_cancel)."""
        self._chip_pin_total = int(total)
        self._chip_pin_names = list(names or [])
        self._chip_pin_next = 1
        self.set_mode("chip_pins")

    def _chip_pin_name(self, n: int) -> str:
        names = getattr(self, "_chip_pin_names", None) or []
        return names[n - 1] if 0 < n <= len(names) else str(n)

    def _chip_pins_hint(self):
        if self._chip_pin_next <= self._chip_pin_total:
            nm = self._chip_pin_name(self._chip_pin_next)
            which = (f"pin {nm} ({self._chip_pin_next} of {self._chip_pin_total})"
                     if nm != str(self._chip_pin_next)
                     else f"pin {nm} of {self._chip_pin_total}")
            return (f"Chip Wizard: click where {which} goes. "
                    f"Esc cancels -- the half-built cell is left in the design.")
        return "Chip Wizard: done."

    def _chip_pin_click(self, e):
        x, y = self.to_dbu(e.x, e.y)
        pt = self._next_draw_point(x, y)
        pin_no = self._chip_pin_next
        self.on_chip_pin(pt, pin_no)
        self._chip_pin_next += 1
        if self._chip_pin_next > self._chip_pin_total:
            self.draw_mode = "select"
            self.selected = None
            self.selected_multi = []
            self.redraw()
            self.on_draw_mode_changed("select")
            # last -- so its "saved to ..." status message is the one
            # left on screen, not the generic Select hint
            self.on_chip_pins_done()
        else:
            self.redraw()
            self.on_mode_status(self._chip_pins_hint())

    def start_delete_bond(self):
        """Edit > Delete Wire Bond: one click on (or near) a bond wire
        removes it -- connector Path and both end discs -- via
        on_commit("del_bond", ...). Stays armed; Esc exits to Select."""
        self.set_mode("del_bond")

    def start_delete_via(self):
        """Edit > Delete Via: one click on a via removes it via
        on_commit("del_via", ...). Stays armed; Esc exits to Select."""
        self.set_mode("del_via")

    def start_move_sli(self):
        """Edit > Move SLI End: click the end of an SLI, then where on the
        same copper it should start (on_commit("move_sli", ...)). Stays
        armed; Esc exits to Select."""
        self.set_mode("move_sli")

    def _move_sli_hint(self):
        if self._pending_points:
            return ("Move SLI End: click where on the same copper (track, pad, finger) "
                    "the SLI should start; Esc cancels")
        return ("Move SLI End: click the end of an SLI to move it -- Interactive Route "
                "then starts the route there; Esc stops")

    def start_move_bond(self):
        """Edit > Move Wire Bond: click the bond wire to move, then click
        the destination point; the bond is translated by that delta via
        on_commit("move_bond", ...). Stays armed; Esc exits to Select."""
        self.set_mode("move_bond")

    def start_move_finger(self):
        """Edit > Move Bond Finger: click a finger, then its new centre --
        the wires on it follow (on_commit("move_finger", ...)). Live
        preview through hybrid_hooks.finger_preview(). Stays armed."""
        self.set_mode("move_finger")

    def start_resize_resistor(self):
        """Edit > Resize Resistor: click an imported printed resistor, then
        the point that sets its new body length (on_commit("resize_res",
        ...)); the value is read out live through hybrid_hooks."""
        self.set_mode("resize_res")

    def start_auto_route(self):
        """Edit > Auto-Route Two Pins: enter the two-click auto-router.
        Click the first pin, click the second, and a clear orthogonal
        trace is routed between them on the 1st routing conductor,
        around other metal on that layer, at the current grid and path
        width (via on_auto_route -> Session.auto_route()). Stays armed
        for the next pair; Esc (cancel_draw()) exits to Select."""
        self._auto_route_a = None
        self.set_mode("auto_route")

    def _auto_route_endpoint(self, e):
        """A click in Auto-Route mode resolves to the pad shape under
        the cursor (so the router lands on its centre and excludes its
        own copper), or, over empty space, the snapped (x, y) point."""
        item = self._pick_item_at(e.x, e.y)
        if item is not None:
            kind, shape = self._item_to_shape[item]
            if kind == "shape" and isinstance(shape, (Rectangle, Polygon)):
                return shape
        x, y = self.to_dbu(e.x, e.y)
        return self._snap(x, y)

    def _auto_route_click(self, e):
        target = self._auto_route_endpoint(e)
        if self._auto_route_a is None:
            self._auto_route_a = target
            self._draw_auto_route_marker(target)
            self.on_mode_status(self._auto_route_hint())
            return
        a, self._auto_route_a = self._auto_route_a, None
        self.delete("preview")
        self.on_auto_route(a, target)
        self.on_mode_status(self._auto_route_hint())

    def _draw_auto_route_marker(self, target):
        """Ring the first picked endpoint while waiting for the second."""
        self.delete("preview")
        if isinstance(target, (Rectangle, Polygon)):
            x0, y0, x1, y1 = target.bbox()
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        else:
            cx, cy = target
        px, py = self.to_px(cx, cy)
        r = 7
        self.create_oval(px - r, py - r, px + r, py + r, outline="#00d0ff",
                          width=2, tags="preview")
        self.create_line(px - r - 3, py, px + r + 3, py, fill="#00d0ff", tags="preview")
        self.create_line(px, py - r - 3, px, py + r + 3, fill="#00d0ff", tags="preview")

    def _cell_origin_click(self, e):
        """A click in "cell_origin" mode: the snapped point becomes the
        new cell's local (0, 0). Restores the stashed selection, drops
        back to Select, and wraps it into the cell via
        create_cell_from_selection()."""
        x, y = self.to_dbu(e.x, e.y)
        ox, oy = self._next_draw_point(x, y)
        name = self._pending_cell_name
        items = self._pending_cell_items
        replace = self._pending_cell_replace
        self._pending_cell_name = None
        self._pending_cell_items = []
        self._pending_cell_replace = False
        self.draw_mode = "select"
        self.selected = None
        self.selected_multi = list(items)
        self.on_draw_mode_changed("select")
        try:
            self.create_cell_from_selection(name, (int(round(ox)), int(round(oy))),
                                             replace=replace)
        except CellError as err:
            dialogs.show_error("Create Cell from Selection", str(err), parent=self)
            self.redraw()
            self.on_mode_status(self._mode_hint())
            return
        self.on_mode_status(self._mode_hint())

    def _undo_point(self):
        if self._pending_points:
            self._pending_points.pop()
            self._update_preview(*self._last_mouse_dbu)

    def undo_draw_point(self) -> bool:
        """If a segmented shape (Path/Polygon/Route) is being drawn and
        has at least one point down, drop the last one and report True
        -- so Undo (Ctrl+Z / Edit > Undo) backs a path off a segment at
        a time while you're drawing it, the same as Backspace, instead
        of running a full session undo. Returns False when there's
        nothing pending, letting the caller fall through to the real
        undo."""
        if self.draw_mode in ("poly", "path", "route") and self._pending_points:
            n = len(self._pending_points)
            self._pending_points.pop()
            self._update_preview(*self._last_mouse_dbu)
            left = len(self._pending_points)
            self.on_mode_status(
                f"removed the last point ({left} left) -- "
                f"click to add, double-click/Enter to finish"
                if left else f"removed the last point -- click to start again"
            )
            return True
        return False

    def finish_draw(self):
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            self.iroute_tool.accept()
            return
        if self.draw_mode == "poly":
            self._commit_poly()
        elif self.draw_mode == "path":
            self._commit_path()
        elif self.draw_mode == "route":
            self._commit_route()

    # --- snapping -----------------------------------------------------
    # --- interactive placement ----------------------------------------
    def start_carry(self, ref, on_done=None, on_cancel=None):
        """Hang the placed part ``ref`` on the cursor: it follows the mouse
        (centred on it, on the snap grid) with its straight-line
        interconnects, R turns it, M mirrors it, a click drops it and Esc
        cancels. on_done(ref) / on_cancel(ref) are called at the end;
        nothing here adds an undo step (the caller placed the part)."""
        self.cancel_draw()
        self._carry = {"ref": ref, "done": on_done, "cancel": on_cancel}
        self.selected = ("sref", ref)
        self.selected_multi = []
        self.focus_set()
        if self._last_mouse_dbu is not None:
            self._carry_to(*self._last_mouse_dbu)
        name = ref.label or ref.cell_name
        self.on_mode_status(f"Placing {name}: move it into place and click to drop -- "
                            "R rotates, M mirrors, Esc cancels")
        self.redraw()

    def carry_mirror(self):
        if self._carry is None:
            return
        ref = self._carry["ref"]
        ref.x_reflection = not ref.x_reflection
        self._carry_to(*(self._last_mouse_dbu or self._carry_centre()))
        self.redraw()

    def _carry_offset(self):
        """Where the part's box centre sits relative to its origin, turned
        and mirrored as the part is now."""
        ref = self._carry["ref"]
        b = self.library.cell_bbox(ref.cell_name)
        if not b:
            return (0.0, 0.0)
        x, y = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
        if ref.x_reflection:
            y = -y
        m = ref.magnification or 1.0
        th = math.radians(float(ref.rotation))
        c, sn = math.cos(th), math.sin(th)
        return ((x * c - y * sn) * m, (x * sn + y * c) * m)

    def _carry_centre(self):
        ox, oy = self._carry_offset()
        return (self._carry["ref"].origin[0] + ox, self._carry["ref"].origin[1] + oy)

    def _carry_to(self, x, y):
        """Put the carried part's centre at (x, y), its origin on the grid."""
        ox, oy = self._carry_offset()
        self._carry["ref"].origin = self._snap(x - ox, y - oy)

    def _finish_carry(self, drop):
        c, self._carry = self._carry, None
        # the click that dropped it is not the start of a drag
        self._drag_start_mouse = None
        self._drag_snapshot = None
        self._marquee_start_mouse = None
        self._group_drag = False
        self.selected = ("sref", c["ref"]) if drop else None
        self.redraw()
        cb = c["done"] if drop else c["cancel"]
        if cb is not None:
            cb(c["ref"])

    def _snap(self, x, y):
        if not self.snap_enabled or self.snap_dbu <= 0:
            return (int(round(x)), int(round(y)))
        s = self.snap_dbu
        return (int(round(x / s)) * s, int(round(y / s)) * s)

    def _constrain_to_ortho(self, x0, y0, x, y):
        """Snap raw candidate point (x, y) onto the nearest of the 8
        compass/diagonal directions (0/45/90/.../315 degrees) from
        (x0, y0) -- the last point already placed -- so the segment
        from (x0, y0) is always horizontal, vertical, or a clean
        45-degree diagonal. Used by Path/Route drawing when
        self.ortho_enabled is on; see _next_draw_point().

        The distance travelled along that direction is preserved (and
        snapped to the current grid, same as _snap(), if snapping is
        on) rather than the raw (x, y) itself -- so an ortho segment's
        LENGTH still lands on-grid even though a 45-degree diagonal's
        endpoint generally won't (cos/sin 45 degrees isn't a grid
        multiple of the perpendicular axis; this matches how real
        45-degree routing works in any EDA tool)."""
        dx, dy = x - x0, y - y0
        if dx == 0 and dy == 0:
            return (x0, y0)
        length = math.hypot(dx, dy)
        if self.snap_enabled and self.snap_dbu > 0:
            length = round(length / self.snap_dbu) * self.snap_dbu
        angle = round(math.atan2(dy, dx) / (math.pi / 4)) * (math.pi / 4)
        nx = x0 + length * math.cos(angle)
        ny = y0 + length * math.sin(angle)
        return (int(round(nx)), int(round(ny)))

    def _next_draw_point(self, x, y):
        """Turn a raw DBU cursor position into the point a click would
        actually place: grid-snapped via _snap(), and -- for Polygon/
        Path/Route drawing, once at least one point is already pending,
        with self.ortho_enabled on -- further constrained to a clean
        horizontal/vertical/45-degree segment from the last point via
        _constrain_to_ortho(). Shared by _on_click() and _on_motion()
        so the rubber-band preview always shows exactly the point a
        click would commit, never a raw diagonal the click wouldn't
        actually land on. (A polygon's implicit closing edge back to the
        first point is not constrained -- only the segments you draw.)"""
        self._snap_pad = None
        pad = self._pad_under(x, y)
        if pad is not None:
            # a track that meets a pad ends on its centre (the leg into it
            # square to the pad, see _pad_elbow)
            self._snap_pad = pad
            return (int(round((pad[0] + pad[2]) / 2.0)), int(round((pad[1] + pad[3]) / 2.0)))
        if (self.ortho_enabled and self.draw_mode in ("poly", "path", "route")
                and self._pending_points):
            x0, y0 = self._pending_points[-1]
            return self._close_magnet(self._constrain_to_ortho(x0, y0, x, y))
        if self.draw_mode == "poly" and self._pending_points:
            return self._close_magnet(self._snap(x, y))
        return self._snap(x, y)

    #: Screen pixels within which a polygon's horizontal / vertical edge
    #: snaps onto the closing guide (see _close_guide()).
    CLOSE_GUIDE_PX = 8

    # --- tracks snap to pad centres --------------------------------------
    #: Route, and Path on a conductor layer: a click on a pad, or within
    #: this many screen pixels of one, lands on the pad's centre
    PAD_SNAP_PX = 6
    #: conductor rectangles up to this size (DBU) count as pads a track
    #: ends on (bond fingers, jumper lands); bigger ones are copper fill
    PAD_SNAP_MAX_DBU = 2000
    _snap_pad = None
    _pad_cache = None

    def _snap_pads(self):
        """[(x0, y0, x1, y1)] of every pad a track can end on in the cell
        being edited, on the route layers: the numbered pads of each placed
        part (nested cells included), numbered instances and pins drawn in
        the cell itself (I/O pads), and the small conductor rectangles a wire
        bond lands on (bond fingers, jumper lands). A printed resistor's
        termination counts only where it is bare -- outside its ink and
        glaze. Cached until the cell changes."""
        from ..core.shapes import Polygon as _Poly, Rectangle as _Rect
        lib = self.library
        cell = lib.cells.get(self.cell_name) if self.cell_name else None
        if cell is None:
            return []
        layers = {self.route_layer_a, self.route_layer_b}
        sig = (self.cell_name, len(cell.shapes), len(cell.srefs), tuple(sorted(layers)),
               tuple((r.cell_name, tuple(r.origin), r.rotation, r.x_reflection) for r in cell.srefs),
               tuple(sh.bbox() for sh in cell.shapes if isinstance(sh, _Rect) and sh.layer in layers))
        if self._pad_cache is not None and self._pad_cache[0] == sig:
            return self._pad_cache[1]
        from ..scripting.hybridroute import _pinned_boxes, _xf
        boxes = []
        for sh in cell.shapes:
            if sh.layer not in layers or not isinstance(sh, (_Rect, _Poly)):
                continue
            x0, y0, x1, y1 = sh.bbox()
            if getattr(sh, "pin", "") or (isinstance(sh, _Rect) and x1 - x0 <= self.PAD_SNAP_MAX_DBU
                                          and y1 - y0 <= self.PAD_SNAP_MAX_DBU):
                boxes.append((x0, y0, x1, y1))
        own = None
        for r in cell.srefs:
            try:
                if getattr(r, "pin", ""):
                    # a numbered instance (an I/O pad): its box, as the cell's
                    # own pinned boxes give it
                    if own is None:
                        own = _pinned_boxes(lib, self.cell_name, layers)
                    b = own.get(str(r.pin))
                    if b:
                        boxes.append(b)
                    continue
                f = _xf(r)
                own_pads = list(_pinned_boxes(lib, r.cell_name, layers, f).values())
                cover = self._covering_boxes(r.cell_name, f)
                boxes.extend(self._clip_pad(b, cover) for b in own_pads)
            except Exception:
                continue
        self._pad_cache = (sig, boxes)
        return boxes

    def _covering_boxes(self, cell_name, f):
        """World boxes of a part's printed-resistor ink and glaze: a track
        can't join a termination where they lie over it."""
        from ..io.techfile import load_resistor_geometry_rules
        try:
            g = load_resistor_geometry_rules(self.library)
            lays = {int(v) for v in (g.get("ink_layers") or {}).values()}
            if isinstance(g.get("glaze_layer"), int) and g["glaze_layer"] >= 0:
                lays.add(int(g["glaze_layer"]))
        except Exception:
            return []
        cell = self.library.cells.get(cell_name)
        out = []
        for sh in (cell.shapes if cell is not None else []):
            if sh.layer not in lays:
                continue
            x0, y0, x1, y1 = sh.bbox()
            q = [f(p) for p in ((x0, y0), (x1, y1), (x0, y1), (x1, y0))]
            out.append((min(p[0] for p in q), min(p[1] for p in q),
                        max(p[0] for p in q), max(p[1] for p in q)))
        return out

    @staticmethod
    def _clip_pad(b, cover):
        """Pad box ``b`` less the part of it ``cover`` boxes lie over right
        across it (a resistor termination under its ink and glaze): its
        centre is then the bare conductor's centre."""
        x0, y0, x1, y1 = b
        for c0, d0, c1, d1 in cover:
            if c1 <= x0 or c0 >= x1 or d1 <= y0 or d0 >= y1:
                continue
            if d0 <= y0 and d1 >= y1:                   # spans it top to bottom
                if c0 <= x0 < c1 < x1:
                    x0 = c1
                elif x0 < c0 < x1 <= c1:
                    x1 = c0
            elif c0 <= x0 and c1 >= x1:                 # spans it side to side
                if d0 <= y0 < d1 < y1:
                    y0 = d1
                elif y0 < d0 < y1 <= d1:
                    y1 = d0
        return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else b

    def _pad_under(self, x, y):
        """The pad (box) a Route / conductor-layer Path click at DBU (x, y)
        lands on, or None: the smallest one under the cursor or within
        PAD_SNAP_PX of it."""
        if self.draw_mode == "route":
            pass
        elif self.draw_mode == "path":
            if self.current_layer not in (self.route_layer_a, self.route_layer_b):
                return None
        else:
            return None
        tol = self.PAD_SNAP_PX / max(self.scale, 1e-9)
        best, ba = None, None
        try:
            pads = self._snap_pads()
        except Exception:
            return None
        for b in pads:
            if b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol:
                a = (b[2] - b[0]) * (b[3] - b[1])
                if best is None or a < ba:
                    best, ba = b, a
        return best

    def _pad_elbow(self, pt):
        """With ortho routing on and a point already placed: the corner to
        put before ``pt`` (a pad centre, see _next_draw_point) so the last
        leg enters the pad square to it -- along the pad's long side --
        or None when the straight leg is already 0/45/90 degrees."""
        if not (self.ortho_enabled and self._snap_pad is not None and self._pending_points
                and self.draw_mode in ("path", "route")):
            return None
        (x0, y0), (x, y) = self._pending_points[-1], pt
        dx, dy = x - x0, y - y0
        if dx == 0 or dy == 0 or abs(dx) == abs(dy):
            return None
        b = self._snap_pad
        if (b[2] - b[0]) >= (b[3] - b[1]):
            return (x0, y)          # along the wide pad: the last leg is horizontal
        return (x, y0)              # along the tall pad: the last leg is vertical

    def _close_guide(self, pt):
        """Polygon drawing, from the second point on: when the edge being
        drawn (last point -> ``pt``) is horizontal, the vertical through
        the first vertex is where it should stop so the polygon closes
        with a vertical edge (and the horizontal through it for a
        vertical edge). Returns (axis, guide, corner): axis "x" (a
        vertical guide at x = guide) or "y", and the corner point on the
        guide -- or None."""
        if self.draw_mode != "poly" or len(self._pending_points) < 2:
            return None
        (fx, fy), (lx, ly) = self._pending_points[0], self._pending_points[-1]
        px, py = pt
        if py == ly and px != lx and fx != lx:
            return ("x", fx, (fx, ly))
        if px == lx and py != ly and fy != ly:
            return ("y", fy, (lx, fy))
        return None

    def _close_magnet(self, pt):
        """The point ``pt`` pulled onto the closing guide when it is within
        CLOSE_GUIDE_PX of it (see _close_guide())."""
        g = self._close_guide(pt)
        if g is None:
            return pt
        axis, guide, corner = g
        tol = self.CLOSE_GUIDE_PX / max(self.scale, 1e-9)
        if abs((pt[0] if axis == "x" else pt[1]) - guide) <= tol:
            return (int(round(corner[0])), int(round(corner[1])))
        return pt

    def _draw_close_guide(self, mouse_x, mouse_y):
        """The closing guide while drawing a polygon: a dashed line through
        the first vertex across the view, square to the edge being drawn,
        and a ring on the corner where that edge should stop -- green
        when the cursor is on it (click there, then the closing edge is
        square)."""
        g = self._close_guide((mouse_x, mouse_y))
        was_on = getattr(self, "_close_guide_on", False)
        self._close_guide_on = False
        if g is None:
            if was_on:
                self.on_mode_status(self._mode_hint())
            return
        axis, guide, corner = g
        w, h = max(self.winfo_width(), 1), max(self.winfo_height(), 1)
        gx, gy = self.to_px(guide if axis == "x" else 0, guide if axis == "y" else 0)
        fx, fy = self.to_px(*self._pending_points[0])
        cx, cy = self.to_px(*corner)
        on = (round(mouse_x), round(mouse_y)) == (round(corner[0]), round(corner[1]))
        col = "#30ff60" if on else "#ffa040"
        if axis == "x":
            self.create_line(gx, 0, gx, h, fill=col, dash=(6, 4), tags="preview")
        else:
            self.create_line(0, gy, w, gy, fill=col, dash=(6, 4), tags="preview")
        self.create_line(fx, fy, cx, cy, fill=col, width=2, arrow=tk.LAST, tags="preview")
        r = 6
        self.create_oval(cx - r, cy - r, cx + r, cy + r, outline=col, width=2, tags="preview")
        self._close_guide_on = on
        if on and not was_on:
            self.on_mode_status("Polygon: on the closing line -- click here, then double-click/"
                                "Enter closes it square")
        elif was_on and not on:
            self.on_mode_status(self._mode_hint())

    # --- mouse handlers -----------------------------------------------
    def _pan_start_evt(self, e):
        self._pan_start = (e.x, e.y, self.offset_x, self.offset_y)

    def _pan_move_evt(self, e):
        if not self._pan_start:
            return
        sx, sy, ox, oy = self._pan_start
        new_offset_x = ox + (e.x - sx)
        new_offset_y = oy + (e.y - sy)
        dx = new_offset_x - self.offset_x
        dy = new_offset_y - self.offset_y
        self.offset_x = new_offset_x
        self.offset_y = new_offset_y
        # Translate the existing canvas items instead of a full
        # delete-and-recreate redraw() on every pixel of mouse movement --
        # move() is a native, near-free canvas operation, whereas redraw()
        # rebuilds the grid (thousands of dots) and every shape from
        # scratch. The grid was pre-drawn with a pan buffer (see
        # _draw_grid) so short pans don't reveal gaps; _pan_end_evt() does
        # one real redraw once the pan finishes to fix up the view exactly.
        self.move("all", dx, dy)

    def _pan_end_evt(self, e):
        self._pan_start = None
        self.redraw()

    def _on_wheel(self, e):
        factor = 1.1 if e.delta > 0 else 1 / 1.1
        self.zoom(factor, e.x, e.y)

    def _on_motion(self, e):
        if self._carry is not None:
            x, y = self.to_dbu(e.x, e.y)
            self._last_mouse_dbu = (x, y)
            self._carry_to(x, y)
            o = self._carry["ref"].origin
            self.on_status(f"x={dbu_to_mm(o[0]):.3f} mm  y={dbu_to_mm(o[1]):.3f} mm")
            self._schedule_redraw()
            return
        x, y = self.to_dbu(e.x, e.y)
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            self._last_mouse_dbu = (x, y)
            self.on_status(f"x={dbu_to_mm(x):.3f} mm  y={dbu_to_mm(y):.3f} mm")
            self.iroute_tool.motion(x, y)
            return
        sx, sy = self._next_draw_point(x, y)
        self._last_mouse_dbu = (sx, sy)
        self.on_status(f"x={dbu_to_mm(sx):.3f} mm  y={dbu_to_mm(sy):.3f} mm")
        self._update_preview(sx, sy)
        self._draw_snap_cursor(sx, sy)
        self._hover_bond(x, y)

    def _hover_bond(self, x, y):
        """Hovering a wire bond (Select, Move Bond Finger, Resize Resistor
        before the first click) highlights it and puts its length, loop
        height, wire and departure angle in the status bar."""
        self.delete("hoverbond")
        hooks = getattr(self, "hybrid_hooks", None)
        if hooks is None or self.draw_mode not in ("select", "move_finger", "resize_res"):
            return
        if self.draw_mode != "select" and self._pending_points:
            return
        try:
            info = hooks.bond_info((x, y), 6.0 / max(self.scale, 1e-9))
        except Exception:
            info = None
        if not info:
            return
        q0, q1 = self.to_px(*info["a"]), self.to_px(*info["b"])
        self.create_line(*q0, *q1, fill="#ffd400", width=3, tags="hoverbond")
        self.on_status(info["text"])

    def _draw_snap_cursor(self, x, y):
        """A crosshair marker at the snapped grid point the next click
        will land on. The real OS pointer can't be warped onto the grid
        without janky side effects, so this stands in as the visual
        'snapped position' indicator, the way most CAD tools do it."""
        self.delete("snapcursor")
        if not self.snap_enabled:
            return
        px, py = self.to_px(x, y)
        r = 6
        self.create_line(px - r, py, px + r, py, fill="#00ffcc", width=1, tags="snapcursor")
        self.create_line(px, py - r, px, py + r, fill="#00ffcc", width=1, tags="snapcursor")
        self.create_oval(px - 2, py - 2, px + 2, py + 2, outline="#00ffcc", tags="snapcursor")

    def _on_click(self, e):
        self.focus_set()
        if self._carry is not None:
            self._carry_to(*self.to_dbu(e.x, e.y))
            self._finish_carry(True)
            return
        if self.draw_mode == "pan":
            self._pan_start_evt(e)
            return
        if self.draw_mode == "select":
            self._select_click(e)
            return
        if self.draw_mode == "iroute" and self.iroute_tool is not None:
            self.iroute_tool.click(e)
            return
        if self.draw_mode == "pin_number":
            self._pin_number_click(e)
            return
        if self.draw_mode == "auto_route":
            self._auto_route_click(e)
            return
        if self.draw_mode == "chip_pins":
            self._chip_pin_click(e)
            return
        if self.draw_mode == "cell_origin":
            self._cell_origin_click(e)
            return
        x, y = self.to_dbu(e.x, e.y)
        pt = self._next_draw_point(x, y)

        if self.draw_mode == "rect":
            self._pending_points.append(pt)
            if len(self._pending_points) == 2:
                self._commit_rect()
        elif self.draw_mode == "circle":
            self._pending_points.append(pt)
            if len(self._pending_points) == 2:
                self._commit_circle()
        elif self.draw_mode in ("poly", "path", "route"):
            corner = self._pad_elbow(pt)
            if corner is not None:
                self._pending_points.append(corner)
            self._pending_points.append(pt)
            self._update_preview(*pt)
            if self._snap_pad is not None:
                self.on_mode_status("on the pad's centre")
        elif self.draw_mode == "text":
            self._pending_points = [pt]
            self._prompt_text()
        elif self.draw_mode == "sref":
            self._pending_points = [pt]
            self._prompt_sref()
        elif self.draw_mode == "aref":
            self._pending_points = [pt]
            self._prompt_aref()
        elif self.draw_mode == "zoomwin":
            # Pixel coordinates, not the snapped DBU `pt` computed above
            # -- zooming to a view is a screen-space drag, not geometry.
            self._zoomwin_start = (e.x, e.y)
        elif self.draw_mode == "measure":
            # A fresh first click starts a new measurement -- drop
            # whatever the previous one left on screen rather than
            # letting it linger once a new one is started.
            if not self._pending_points:
                self.delete("measure_result")
            self._pending_points.append(pt)
            if len(self._pending_points) == 2:
                self._commit_measure()
        elif self.draw_mode == "wire_bond":
            self._pending_points.append(pt)
            if len(self._pending_points) == 2:
                self._commit_wire_bond()
            else:
                self._update_preview(*pt)
        elif self.draw_mode == "del_bond":
            self._pending_points = [pt]
            self._commit_del_bond()
        elif self.draw_mode == "hilite":
            if self.on_commit:
                self.on_commit("hilite", self.current_layer, [pt], {})
        elif self.draw_mode in ("xover2", "xbond"):
            self._pending_points.append(pt)
            if len(self._pending_points) >= 2:
                pts, self._pending_points = self._pending_points[:2], []
                self.delete("preview")
                if self.on_commit:
                    self.on_commit(self.draw_mode, self.current_layer, pts, {})
                self.on_mode_status(self._xover_hint(self.draw_mode))
            else:
                self._update_preview(*pt)
                self.on_mode_status(self._xover_hint(self.draw_mode))
        elif self.draw_mode == "del_xover":
            self.delete("preview")
            if self.on_commit:
                self.on_commit("del_xover", self.current_layer, [pt], {})
        elif self.draw_mode == "ripup":
            self._pending_points.append(pt)
            if len(self._pending_points) >= 2:
                pts, self._pending_points = self._pending_points[:2], []
                self.delete("preview")
                if self.on_commit:
                    self.on_commit("ripup", self.current_layer, pts, {})
            else:
                self.delete("preview")
                px, py = self.to_px(*pt)
                self.create_oval(px - 7, py - 7, px + 7, py + 7, outline=self.SLI_FOCUS_COLOR,
                                 width=2, tags="preview")
                self.on_mode_status(self._ripup_hint())
        elif self.draw_mode == "del_via":
            self.delete("preview")
            if self.on_commit:
                self.on_commit("del_via", self.current_layer, [pt], {})
            self.on_mode_status(self._del_via_hint())
        elif self.draw_mode == "move_sli":
            if not self._pending_points:
                end = self._sli_end_near(pt)
                if end is None:
                    self.on_mode_status("Move SLI End: no SLI end there -- click on the end "
                                        "of an SLI")
                    return
                self._pending_points.append(end)
                self._update_preview(*pt)
                self.on_mode_status(self._move_sli_hint())
            else:
                grab = self._pending_points[0]
                self._pending_points = []
                self.delete("preview")
                if self.on_commit:
                    self.on_commit("move_sli", self.current_layer, [grab, pt], {})
                self.on_mode_status(self._move_sli_hint())
        elif self.draw_mode == "move_bond":
            self._pending_points.append(pt)
            if len(self._pending_points) == 2:
                self._commit_move_bond()
            else:
                self._update_preview(*pt)
                self.on_mode_status(self._move_bond_hint())
        elif self.draw_mode in ("move_finger", "resize_res"):
            hooks = getattr(self, "hybrid_hooks", None)
            if not self._pending_points:
                ok = hooks is not None and (
                    hooks.finger_at(pt) if self.draw_mode == "move_finger"
                    else hooks.resistor_at(pt)) is not None
                if not ok:
                    what = "bond finger" if self.draw_mode == "move_finger" else \
                        "printed resistor"
                    self.on_mode_status(f"No {what} there -- click on one (Esc stops)")
                    return
                self._pending_points.append(pt)
                self._update_preview(*pt)
                self.on_mode_status(self._mode_hint())
            else:
                grab = self._pending_points[0]
                self._pending_points = []
                self.delete("preview")
                if self.on_commit:
                    self.on_commit(self.draw_mode, self.current_layer, [grab, pt], {})
                self.on_mode_status(self._mode_hint())

    def _on_double_click(self, e):
        if self.draw_mode == "select":
            item = self._pick_item_at(e.x, e.y)
            if item is not None:
                kind, shape = self._item_to_shape[item]
                if kind in ("sref_label", "sref_reftext"):
                    kind = "sref"   # edit the instance (Label text lives there)
                _open_edit_dialog(self, kind, shape, on_done=self._after_edit,
                                   checkpoint=self.checkpoint)
            return
        if self.draw_mode == "poly":
            self._commit_poly()
        elif self.draw_mode == "path":
            self._commit_path()
        elif self.draw_mode == "route":
            self._commit_route()

    # --- selection / move / edit / delete --------------------------------
    VERTEX_HIT_PX = 6
    EDGE_HIT_PX = 5

    #: Radius (screen px) of the endpoint markers _draw_measure_overlay()
    #: draws at each end of a Measure tool line -- bumped up from the
    #: original 3px so the endpoints read clearly at a glance instead of
    #: needing to zoom in to see exactly where the line lands.
    MEASURE_POINT_RADIUS = 6

    def _pick_item_at(self, ex, ey):
        # Among every selectable item under the cursor, pick the one with
        # the SMALLEST on-screen bounding box -- clicking a resistor that
        # sits inside a big package / board instance selects the resistor,
        # not the container, whichever was drawn on top and even when the
        # small part's own geometry is unfilled outline (only its
        # invisible full-bbox hit-region is under the cursor). Ties (equal
        # area) go to the topmost, i.e. the last in stacking order.
        items = self.find_overlapping(ex - 3, ey - 3, ex + 3, ey + 3)
        best = None
        best_area = None
        for item in items:                       # bottom -> top
            if item not in self._item_to_shape:
                continue
            bb = self.bbox(item)
            area = abs((bb[2] - bb[0]) * (bb[3] - bb[1])) if bb else 0.0
            if best is None or area <= best_area:
                best, best_area = item, area
        return best

    def _editable_point_shapes(self):
        """Polygon/Path/Rectangle shapes in the current cell — the ones
        whose individual vertices/edges can be grabbed and edited
        directly. A Rectangle is promoted to a Polygon the moment one of
        its vertices/edges is actually reshaped (see
        _promote_rect_to_polygon) -- a stretched rectangle edge is just a
        quadrilateral -- so it gets the same free vertex/edge editing a
        Polygon has. Shapes on a hidden layer are excluded -- selection
        only ever picks up what's actually visible on screen, the same
        as whole-shape/sref selection (_pick_item_at, backed by
        _item_to_shape, which redraw() only populates for visible
        layers) already does."""
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return []
        return [s for s in cell.shapes if isinstance(s, (Polygon, Path, Rectangle))
                and self.library.layers[s.layer].visible]

    def _promote_rect_to_polygon(self, rect):
        """Swap a Rectangle for a Polygon carrying the same points,
        layer, datatype and pin, in place in the current cell, so its
        vertices and edges can be reshaped freely the way a Polygon's
        can. The caller checkpoints; this does not. Returns the new
        Polygon, or `rect` unchanged if it isn't in the current cell."""
        cell = self.library.cells.get(self.cell_name)
        if cell is None or rect not in cell.shapes:
            return rect
        poly = Polygon(layer=rect.layer, points=list(rect.points),
                       datatype=rect.datatype, pin=rect.pin)
        cell.shapes[cell.shapes.index(rect)] = poly
        return poly

    def _hit_test_vertex(self, ex, ey):
        best = None
        best_d2 = self.VERTEX_HIT_PX ** 2
        for shape in self._editable_point_shapes():
            for i, p in enumerate(shape.points):
                px, py = self.to_px(*p)
                d2 = (px - ex) ** 2 + (py - ey) ** 2
                if d2 <= best_d2:
                    best_d2 = d2
                    best = (shape, i)
        return best

    def _hit_test_edge(self, ex, ey):
        best = None
        best_d = self.EDGE_HIT_PX
        for shape in self._editable_point_shapes():
            pts = shape.points
            n = len(pts)
            edge_count = n - 1 if isinstance(shape, Path) else n  # Polygon/Rectangle are closed
            for i in range(edge_count):
                j = (i + 1) % n
                pa = self.to_px(*pts[i])
                pb = self.to_px(*pts[j])
                d = _dist_point_to_segment(ex, ey, pa[0], pa[1], pb[0], pb[1])
                if d <= best_d:
                    best_d = d
                    best = (shape, i, j)
        return best

    def _select_click(self, e):
        try:
            self._select_click_dbu = self.to_dbu(e.x, e.y)   # Continue Path's end pick
        except Exception:
            self._select_click_dbu = None
        self._select_click_impl(e)
        self.on_select()

    def _select_click_impl(self, e):
        # A fresh click starts a possible new drag -- reset so the next
        # _on_drag_motion (if any) pushes exactly one undo checkpoint.
        self._drag_checkpointed = False
        self._die_attached = []
        self._bond_attached = []
        # Priority: a vertex under the cursor wins over an edge, which
        # wins over the whole-shape/sref pick — matches "click the edge
        # moves the edge, click the vertex moves the vertex" behaviour.
        # Not on a wire bond: dragging its end point alone would pull it
        # off its finger or die pad (see _bond_pick()).
        vhit = self._hit_test_vertex(e.x, e.y)
        if vhit and (self._is_bond(vhit[0]) or self._no_reshape(vhit[0])):
            vhit = None
        if vhit:
            shape, idx = vhit
            self.selected = ("vertex", shape, idx)
            self.selected_multi = []
            self._marquee_start_mouse = None
            self._group_drag = False
            self._drag_start_mouse = self.to_dbu(e.x, e.y)
            self._drag_snapshot = list(shape.points)
            self.redraw()
            return

        ehit = self._hit_test_edge(e.x, e.y)
        if ehit and (self._is_bond(ehit[0]) or self._no_reshape(ehit[0])):
            ehit = None
        if ehit:
            shape, i, j = ehit
            self.selected = ("edge", shape, (i, j))
            self.selected_multi = []
            self._marquee_start_mouse = None
            self._group_drag = False
            self._drag_start_mouse = self.to_dbu(e.x, e.y)
            self._drag_snapshot = list(shape.points)
            # a routed track's segment ending on a via drags the via with
            # it -- its pads on both conductors (or its via cell), its
            # dielectric window -- and the tracks meeting it there
            self._edge_attached = self._via_attachments(shape, (i, j))
            self.redraw()
            return

        item = self._pick_item_at(e.x, e.y)
        if item is None:
            # Empty space: clear the current selection and start tracking
            # a possible window-select (marquee) drag -- see
            # _on_drag_motion/_finish_marquee. If the mouse never moves
            # past the drag threshold, this ends up as a plain
            # click-to-deselect (nothing further happens on release).
            self.selected = None
            self.selected_multi = []
            self._drag_start_mouse = None
            self._group_drag = False
            self._marquee_start_mouse = (e.x, e.y)
            self.redraw()
            return

        kind, shape = self._item_to_shape[item]
        kind, shape = self._bond_pick(kind, shape)
        self._marquee_start_mouse = None

        if kind == "sref_label":
            # Dragging the floated ref-des moves it relative to the part
            # (updates ref.label_offset), not the part itself.
            self.selected_multi = []
            self._group_drag = False
            self.selected = ("sref_label", shape)
            self._drag_start_mouse = self.to_dbu(e.x, e.y)
            self._drag_snapshot = tuple(shape.label_offset)
            self.redraw()
            return
        if kind == "sref_reftext":
            # Dragging the baked ref-des Text handle translates that Text
            # inside the instance's own cell.
            baked = self._refdes_baked_shape(shape)
            if baked is None:
                return
            self.selected_multi = []
            self._group_drag = False
            self.selected = ("sref_reftext", shape)
            self._drag_start_mouse = self.to_dbu(e.x, e.y)
            self._drag_snapshot = tuple(baked.origin)
            self.redraw()
            return

        if self.selected_multi and (kind, shape) in self.selected_multi:
            # Clicked on a member of the current window-selection: keep
            # the whole group selected and drag it together.
            self._group_drag = True
            self._drag_start_mouse = self.to_dbu(e.x, e.y)
            movers, self._die_attached, self._group_bond_att = self._group_carry(
                self.selected_multi)
            self._group_snapshot = [(k, s, _geom_snapshot(k, s)) for k, s in movers]
            self.redraw()
            return

        self.selected_multi = []
        self._group_drag = False
        self.selected = (kind, shape)
        self._drag_start_mouse = self.to_dbu(e.x, e.y)
        self._drag_snapshot = _geom_snapshot(kind, shape)
        if kind == "sref":
            # a bare die drags its wire bonds and bond fingers with it
            self._die_attached = self._fanout_of([shape])
        elif kind == "shape":
            # a bond finger drags the ends of its bonds, a bond its discs
            self._bond_attached = self._bond_attachments(shape)
        self.redraw()

    def _fanout_of(self, refs):
        """[(shape, snapshot)] of what moves with the parts ``refs`` (see
        die_attachments), or [] if nothing is wired up or nothing is
        attached."""
        if not refs or self.die_attachments is None:
            return []
        try:
            return [(a, _geom_snapshot("shape", a)) for a in (self.die_attachments(refs) or [])]
        except Exception:
            return []

    #: App sets this: called (debounced) after a segment drag / arrow nudge
    #: has moved a via, to redo the dielectric fill round its new window
    on_vias_moved = None
    VIA_FILL_DELAY_MS = 600

    def _vias_moved(self):
        """A via moved: once editing pauses, have the dielectric redone --
        until then the old fill still covers the via's new spot, and the
        via joins nothing. Debounced, so a run of arrow presses costs one
        regeneration."""
        if self.on_vias_moved is None:
            return
        job = getattr(self, "_via_fill_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        self._via_fill_job = self.after(self.VIA_FILL_DELAY_MS, self._run_vias_moved)

    def _run_vias_moved(self):
        self._via_fill_job = None
        try:
            self.on_vias_moved()
        except Exception:
            pass
        self.redraw()

    def _via_attachments(self, path, ends) -> list:
        """What moves with a dragged segment of a routed track: at each of
        the segment's two vertices that sits on a via (pads on both Route
        Layers' conductors, or a placed via cell), the via's pads, its
        dielectric window and via-cell instance, and every other track on
        either conductor with an end there. [] for anything else."""
        if not isinstance(path, Path):
            return []
        try:
            from ..io.techfile import load_route_rules
            rr = load_route_rules(self.library)
            la, lb = int(rr.get("layer_a", -1)), int(rr.get("layer_b", -1))
        except Exception:
            return []
        if la < 0 or lb < 0 or path.layer not in (la, lb):
            return []
        diel = dielectric_layer_number(self.library)
        via_cell = rr.get("via_cell") or ""
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return []
        out, seen = [], set()
        for idx in ends:
            px, py = path.points[idx]
            pads = []
            for s in cell.shapes:
                if s.layer not in (la, lb, diel) or getattr(s, "pin", "") or \
                        not isinstance(s, (Rectangle, Polygon)) or getattr(s, "datatype", 0) != 0:
                    continue
                x0, y0, x1, y1 = s.bbox()
                w, h = x1 - x0, y1 - y0
                if 0 < w < 5000 and abs(w - h) <= max(2, 0.02 * w) and \
                        abs((x0 + x1) / 2 - px) <= 2 and abs((y0 + y1) / 2 - py) <= 2:
                    pads.append(s)
            refs = [r for r in cell.srefs if via_cell and r.cell_name == via_cell
                    and abs(r.origin[0] - px) <= 2 and abs(r.origin[1] - py) <= 2]
            if not refs and not {la, lb} <= {s.layer for s in pads}:
                continue                          # not a via: a bend, a pad, a bond finger
            for s in pads:
                if id(s) not in seen:
                    seen.add(id(s))
                    out.append(("shape", s, ("points", list(s.points)), None))
            for r in refs:
                if id(r) not in seen:
                    seen.add(id(r))
                    out.append(("shape", r, ("origin", r.origin), None))
            for p in cell.shapes:
                if p is path or not isinstance(p, Path) or p.layer not in (la, lb) or len(p.points) < 2:
                    continue
                for k in (0, len(p.points) - 1):
                    qx, qy = p.points[k]
                    if abs(qx - px) <= 2 and abs(qy - py) <= 2 and (id(p), k) not in seen:
                        seen.add((id(p), k))
                        out.append(("end", p, list(p.points), k))
        return out

    def _on_drag_motion(self, e):
        if self.draw_mode == "pan":
            self._pan_move_evt(e)
            return
        if self.draw_mode == "zoomwin":
            if self._zoomwin_start is not None:
                self._update_zoomwin_preview(e.x, e.y)
            return
        if self.draw_mode != "select":
            return
        if self._marquee_start_mouse is not None:
            self._update_marquee_preview(e.x, e.y)
            return
        if self._group_drag:
            self._drag_group_motion(e)
            return
        if self.selected is None or self._drag_start_mouse is None:
            return
        x, y = self.to_dbu(e.x, e.y)
        dx = x - self._drag_start_mouse[0]
        dy = y - self._drag_start_mouse[1]
        if self.snap_enabled:
            dx, dy = self._snap(dx, dy)

        if not self._drag_checkpointed:
            self.checkpoint()
            self._drag_checkpointed = True

        kind = self.selected[0]
        if kind == "sref_label":
            _, ref = self.selected
            ox, oy = self._drag_snapshot
            ref.label_offset = (int(round(ox + dx)), int(round(oy + dy)))
        elif kind == "sref_reftext":
            _, ref = self.selected
            baked = self._refdes_baked_shape(ref)
            if baked is not None:
                ldx, ldy = self._parent_delta_to_local(ref, dx, dy)
                ox, oy = self._drag_snapshot
                baked.origin = (int(round(ox + ldx)), int(round(oy + ldy)))
        elif kind == "vertex":
            _, shape, idx = self.selected
            if isinstance(shape, Rectangle):     # first drag: becomes a free quad
                shape = self._promote_rect_to_polygon(shape)
                self.selected = ("vertex", shape, idx)
            ox, oy = self._drag_snapshot[idx]
            pts = list(shape.points)
            if (self.ortho_enabled and isinstance(shape, Path)
                    and len(pts) >= 2 and idx in (0, len(pts) - 1)):
                # Dragging a Path's endpoint extends it -- keep the new
                # tip horizontal/vertical/45 from its one neighbour, the
                # same constraint a newly drawn segment gets (see
                # _constrain_to_ortho()), so extending a clean path
                # doesn't leave a slanted last segment. Interior vertices
                # (two neighbours, no single "extend" direction) and
                # Polygon/Rectangle vertices (always closed, no loose
                # end) still move freely.
                nx0, ny0 = pts[1] if idx == 0 else pts[-2]
                new_pt = self._constrain_to_ortho(nx0, ny0, ox + dx, oy + dy)
            else:
                new_pt = (int(round(ox + dx)), int(round(oy + dy)))
            pts[idx] = new_pt
            shape.points = pts
        elif kind == "edge":
            _, shape, (i, j) = self.selected
            if isinstance(shape, Rectangle):     # first drag: becomes a free quad
                shape = self._promote_rect_to_polygon(shape)
                self.selected = ("edge", shape, (i, j))
            oxi, oyi = self._drag_snapshot[i]
            oxj, oyj = self._drag_snapshot[j]
            edx, edy = dx, dy
            if self.ortho_enabled:
                # Push the edge only along its own normal, so it stays
                # parallel to its original orientation: an axis-aligned
                # edge then moves purely perpendicular to itself and the
                # neighbouring edges stay orthogonal (Manhattan reshape).
                # A slanted edge just slides along its perpendicular.
                # Drop the component of the mouse delta that runs along
                # the edge. Toggle "Ortho 45" off for a free edge move.
                evx, evy = oxj - oxi, oyj - oyi
                elen2 = evx * evx + evy * evy
                if elen2:
                    t = (dx * evx + dy * evy) / elen2
                    edx = dx - t * evx
                    edy = dy - t * evy
            pts = list(shape.points)
            pts[i] = (int(round(oxi + edx)), int(round(oyi + edy)))
            pts[j] = (int(round(oxj + edx)), int(round(oyj + edy)))
            shape.points = pts
            _apply_attachments(getattr(self, "_edge_attached", None), edx, edy)
        else:
            _, shape = self.selected
            _apply_translate(shape, self._drag_snapshot, dx, dy)
            for a, snap in self._die_attached:
                _apply_translate(a, snap, dx, dy)
            _apply_attachments(getattr(self, "_bond_attached", None), dx, dy)
        # The data model update above is immediate and synchronous; only
        # the (expensive) visual redraw is coalesced -- see
        # _schedule_redraw(). _on_release() below still forces one last
        # synchronous redraw via _after_edit(), so the final frame is
        # always exact even if a scheduled redraw was still pending.
        self._schedule_redraw()

    def _update_marquee_preview(self, ex, ey):
        self.delete("marquee")
        sx, sy = self._marquee_start_mouse
        if abs(ex - sx) < self.MARQUEE_MIN_PX and abs(ey - sy) < self.MARQUEE_MIN_PX:
            return
        self.create_rectangle(sx, sy, ex, ey, outline="#00d0ff", dash=(3, 2), tags="marquee")

    def _update_zoomwin_preview(self, ex, ey):
        self.delete("zoomwin_box")
        sx, sy = self._zoomwin_start
        if abs(ex - sx) < self.MARQUEE_MIN_PX and abs(ey - sy) < self.MARQUEE_MIN_PX:
            return
        self.create_rectangle(sx, sy, ex, ey, outline="#ffcc00", dash=(4, 2), width=1.5,
                               tags="zoomwin_box")

    def _drag_group_motion(self, e):
        x, y = self.to_dbu(e.x, e.y)
        dx = x - self._drag_start_mouse[0]
        dy = y - self._drag_start_mouse[1]
        if self.snap_enabled:
            dx, dy = self._snap(dx, dy)
        if not self._drag_checkpointed:
            self.checkpoint()
            self._drag_checkpointed = True
        for kind, shape, snapshot in self._group_snapshot:
            _apply_translate(shape, snapshot, dx, dy)
        for a, snap in self._die_attached:
            _apply_translate(a, snap, dx, dy)
        _apply_attachments(getattr(self, "_group_bond_att", None), dx, dy)
        self._schedule_redraw()

    def _schedule_redraw(self):
        """Coalesce rapid successive redraw requests into a single full
        redraw() per Tk idle cycle. Mouse-motion events (dragging a shape,
        panning) can arrive far faster than a full delete-and-recreate
        redraw can keep up with; without this, a drag on anything but a
        tiny design visibly lags behind the cursor."""
        if self._redraw_scheduled:
            return
        self._redraw_scheduled = True
        self.after_idle(self._run_scheduled_redraw)

    def _run_scheduled_redraw(self):
        self._redraw_scheduled = False
        self.redraw()

    def _on_release(self, e):
        if self.draw_mode == "pan":
            self._pan_end_evt(e)
            if self._resume_iroute:
                self.set_mode("iroute")         # a pan from Interactive Route: one drag
            return
        if self.draw_mode == "zoomwin":
            self._finish_zoomwin(e)
            return
        if self._marquee_start_mouse is not None:
            self._finish_marquee(e)
            return
        if self._group_drag:
            self._group_drag = False
            self._drag_start_mouse = None
            self._group_snapshot = None
            self._after_edit()
            return
        moved = self._drag_start_mouse is not None
        snap = self._drag_snapshot
        self._drag_start_mouse = None
        self._drag_snapshot = None
        # only a segment that really moved has moved its vias -- a click
        # (a touch, no movement) must not set off the dielectric refill
        sel = self.selected[1] if self.selected else None
        shifted = (isinstance(snap, list) and sel is not None and hasattr(sel, "points")
                   and [tuple(p) for p in sel.points] != [tuple(p) for p in snap])
        if moved and shifted and any(a[0] == "shape"
                                     for a in (getattr(self, "_edge_attached", None) or [])):
            self._vias_moved()
        self._edge_attached = None
        if moved and self.draw_mode == "select" and self.selected is not None:
            self._after_edit()

    def _finish_marquee(self, e):
        self._finish_marquee_impl(e)
        self.on_select()

    def _finish_marquee_impl(self, e):
        self.delete("marquee")
        sx, sy = self._marquee_start_mouse
        self._marquee_start_mouse = None
        if abs(e.x - sx) < self.MARQUEE_MIN_PX and abs(e.y - sy) < self.MARQUEE_MIN_PX:
            # Never actually dragged -- treat as a plain click-to-deselect
            # (selection was already cleared in _select_click).
            self.redraw()
            return
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            self.redraw()
            return
        x0, y0 = self.to_dbu(sx, sy)
        x1, y1 = self.to_dbu(e.x, e.y)
        rx1, rx2 = sorted((x0, x1))
        ry1, ry2 = sorted((y0, y1))

        picked = []
        for shape in cell.shapes:
            if not self.library.layers[shape.layer].visible:
                # Window-select should only pick up what's actually
                # visible on screen, same as a plain click (_pick_item_at
                # / _editable_point_shapes both already skip hidden
                # layers).
                continue
            bx1, by1, bx2, by2 = shape.bbox()
            if bx1 >= rx1 and bx2 <= rx2 and by1 >= ry1 and by2 <= ry2:
                picked.append(("shape", shape))
        for ref in cell.srefs:
            box = self._cell_bbox_safe(ref.cell_name)
            if box is not None:
                from ..core.library import _transform_bbox
                bx1, by1, bx2, by2 = _transform_bbox(box, ref)
            else:
                ox, oy = ref.origin
                bx1 = bx2 = ox
                by1 = by2 = oy
            if bx1 >= rx1 and bx2 <= rx2 and by1 >= ry1 and by2 <= ry2:
                picked.append(("sref", ref))
        for aref in cell.arefs:
            bx1, by1, bx2, by2 = self._aref_bbox(aref)
            if bx1 >= rx1 and bx2 <= rx2 and by1 >= ry1 and by2 <= ry2:
                picked.append(("aref", aref))

        self.selected = None
        self.selected_multi = picked
        if picked:
            self.on_mode_status(f"{len(picked)} object(s) window-selected")
        self.redraw()

    def _finish_zoomwin(self, e):
        """Complete a Zoom Window drag (draw_mode == "zoomwin"): zoom/
        pan so the dragged box fills the view, then switch back to
        Select -- Zoom Window is a one-shot tool, same convention as
        the marquee-select drag it's modelled on. A drag too small to
        be deliberate (a stray click, same MARQUEE_MIN_PX threshold as
        marquee-select) is treated as a no-op cancel instead of zooming
        to a near-zero-size box."""
        self.delete("zoomwin_box")
        start = self._zoomwin_start
        self._zoomwin_start = None
        if start is None:
            return
        sx, sy = start
        if abs(e.x - sx) >= self.MARQUEE_MIN_PX or abs(e.y - sy) >= self.MARQUEE_MIN_PX:
            x0, y0 = self.to_dbu(sx, sy)
            x1, y1 = self.to_dbu(e.x, e.y)
            self.zoom_to_window(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        self.set_mode("iroute" if self._resume_iroute else "select")

    def _aref_bbox(self, ref):
        """Bounding box (DBU) of an ARef, unioning every array position's
        transformed instance -- same idea as Library.cell_bbox's own
        aref handling, but for a single ARef in isolation (used by
        selection/window-select/highlight, which don't need the whole
        cell's box)."""
        box = self._cell_bbox_safe(ref.cell_name)
        if box is None:
            ox, oy = ref.origin
            return (ox, oy, ox, oy)
        from ..core.library import _transform_bbox
        boxes = []
        for origin in ref.instance_origins():
            instance = SRef(cell_name=ref.cell_name, origin=origin, rotation=ref.rotation,
                             magnification=ref.magnification, x_reflection=ref.x_reflection)
            boxes.append(_transform_bbox(box, instance))
        x1 = min(b[0] for b in boxes)
        y1 = min(b[1] for b in boxes)
        x2 = max(b[2] for b in boxes)
        y2 = max(b[3] for b in boxes)
        return (x1, y1, x2, y2)

    def selection_bbox(self):
        """Combined DBU bounding box (x0, y0, x1, y1) of everything
        currently selected -- a window group or a single shape/instance
        -- or None if nothing selectable is selected (a bare vertex or
        edge doesn't count). Used to give Create Cell from Selection a
        sensible default origin at the selection's lower-left corner
        rather than the design's (0, 0)."""
        from ..core.library import _transform_bbox
        items = list(self.selected_multi)
        if not items and self.selected is not None and self.selected[0] in ("shape", "sref", "aref"):
            items = [self.selected]
        boxes = []
        for kind, obj in items:
            if kind == "shape":
                boxes.append(obj.bbox())
            elif kind == "sref":
                box = self._cell_bbox_safe(obj.cell_name)
                boxes.append(_transform_bbox(box, obj) if box is not None else None)
            elif kind == "aref":
                boxes.append(self._aref_bbox(obj))
        boxes = [b for b in boxes if b is not None]
        if not boxes:
            return None
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def edit_selected(self):
        """Open the property-edit dialog for the current selection —
        the same dialog a double-click on the shape opens. Used by the
        Edit > Edit Selected... menu item as a keyboard/menu-driven
        alternative to double-clicking. Returns True if a dialog was
        opened, False if nothing is selected (vertex/edge selections
        open the dialog for their underlying shape). A window-selection
        of more than one object can't be edited at once -- edit them one
        at a time -- so this only opens the dialog when exactly one
        object is window-selected."""
        sel = self.selected
        if sel is None and len(self.selected_multi) == 1:
            sel = self.selected_multi[0]
        if not sel:
            return False
        kind = sel[0]
        if kind in ("vertex", "edge"):
            shape = sel[1]
            edit_kind = "sref" if isinstance(shape, SRef) else "shape"
            _open_edit_dialog(self, edit_kind, shape, on_done=self._after_edit,
                               checkpoint=self.checkpoint)
        else:
            _, shape = sel
            _open_edit_dialog(self, kind, shape, on_done=self._after_edit,
                               checkpoint=self.checkpoint)
        return True

    def insert_vertex_on_selected_edge(self):
        """Edit > Insert Vertex: add a new point on the currently
        selected edge (Polygon or Path), at the spot on that edge you
        clicked to select it -- click an edge, then call this, rather
        than needing a whole separate "click precisely on the edge to
        add a point" gesture layered onto plain selection. Returns
        False (does nothing) if the selection isn't an edge, or the
        shape is already at its point-count limit."""
        if self.draw_mode != "select" or self.selected is None or self.selected[0] != "edge":
            return False
        _, shape, (i, j) = self.selected
        limit = MAX_POLY_POINTS if isinstance(shape, Polygon) else MAX_PATH_POINTS
        if len(shape.points) >= limit:
            self.on_mode_status(f"can't insert a vertex: shape already has the max {limit} points")
            return False
        # The point on the edge that was actually clicked to select it
        # (see _select_click_impl) -- inserting exactly there, rather
        # than e.g. always the edge's midpoint, is what makes this feel
        # like "add a point here" instead of "add a point somewhere on
        # this edge".
        pt = self._drag_start_mouse
        if pt is None:
            return False
        if self.snap_enabled:
            pt = self._snap(*pt)
        pt = (int(round(pt[0])), int(round(pt[1])))
        self.checkpoint()
        if isinstance(shape, Rectangle):
            shape = self._promote_rect_to_polygon(shape)
        pts = list(shape.points)
        pts.insert(i + 1, pt)
        shape.points = pts
        self.selected = ("vertex", shape, i + 1)
        self.redraw()
        self._after_edit()
        return True

    def delete_selected(self):
        """Delete what is selected -- and with it the leftovers that only
        existed for it: a bond wire's end balls and its finger (when no
        other bond or track uses it), a crossover bridge's contact
        squares and its dielectric strip (scripting.orphans)."""
        cell = self.library.cells.get(self.cell_name)
        before = list(cell.shapes) if cell is not None and self.draw_mode == "select" else None
        self._delete_selected_core()
        if before is None or self.library.cells.get(self.cell_name) is not cell:
            return
        now = {id(s) for s in cell.shapes}
        gone = [s for s in before if id(s) not in now]
        if not gone:
            return
        try:
            from shapely.ops import unary_union
            from ..core.maskops import shape_to_shapely
            from ..scripting.orphans import leftovers_text, remove_leftovers
            geoms = []
            for s in gone:
                try:
                    g = shape_to_shapely(s)
                except Exception:
                    g = None
                if g is not None and not g.is_empty:
                    geoms.append(g)
            if not geoms:
                return
            n = remove_leftovers(self.library, self.cell_name,
                                 near=unary_union(geoms).buffer(5.0))
        except Exception:
            return
        if any(n.values()):
            self.redraw()
            if self.on_edit:
                self.on_edit()
            self.on_mode_status("deleted, with its leftovers: " + leftovers_text(n))

    def _delete_selected_core(self):
        if self.draw_mode != "select":
            return
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return

        if self.selected_multi:
            self.checkpoint()
            for kind, shape in self.selected_multi:
                if kind == "shape" and shape in cell.shapes:
                    cell.shapes.remove(shape)
                elif kind == "sref" and shape in cell.srefs:
                    cell.srefs.remove(shape)
                elif kind == "aref" and shape in cell.arefs:
                    cell.arefs.remove(shape)
            self.selected_multi = []
            self.redraw()
            self._after_edit()
            return

        if self.selected is None:
            return
        kind = self.selected[0]

        if kind == "vertex":
            _, shape, idx = self.selected
            min_pts = 3 if isinstance(shape, (Polygon, Rectangle)) else 2
            if len(shape.points) <= min_pts:
                # The point can't be removed without breaking the shape's
                # minimum -- but the user selected it and pressed Delete,
                # so take that to mean "delete the whole thing" rather
                # than doing nothing.
                if shape not in cell.shapes:
                    return
                self.checkpoint()
                cell.shapes.remove(shape)
                self.selected = None
                self.on_mode_status(
                    f"deleted the whole {type(shape).__name__.lower()} "
                    f"({len(shape.points)} points -- can't drop just one)"
                )
            else:
                self.checkpoint()
                if isinstance(shape, Rectangle):   # 4 pts -> triangle: a polygon now
                    shape = self._promote_rect_to_polygon(shape)
                pts = list(shape.points)
                del pts[idx]
                shape.points = pts
                self.selected = None
        elif kind == "edge":
            _, shape, (i, j) = self.selected
            if not isinstance(shape, Path):
                # A polygon's edges are implied by consecutive vertices,
                # not a segment that can be removed independently
                # without either breaking the closed loop or requiring
                # it to become an open shape -- select a vertex to
                # delete a point instead.
                self.on_mode_status("select a vertex (not an edge) to delete a point "
                                     "-- deleting a polygon edge isn't supported")
                return
            # Deleting a segment out of the middle of a Path can't leave
            # a single, still-connected Path behind -- it splits into up
            # to two independent pieces (dropping either piece if it
            # would be left with under 2 points, e.g. deleting the very
            # first or last segment just trims that end instead of
            # leaving a stray 1-point sliver).
            pts = shape.points
            left = pts[:i + 1]
            right = pts[j:]
            pieces = [p for p in (left, right) if len(p) >= 2]
            if not pieces:
                # The path's only segment -- nothing survives removing it,
                # so Delete on it removes the whole path.
                if shape not in cell.shapes:
                    return
                self.checkpoint()
                cell.shapes.remove(shape)
                self.selected = None
                self.on_mode_status("deleted the whole 2-point path")
            else:
                self.checkpoint()
                new_shapes = [Path(layer=shape.layer, points=p, width=shape.width,
                                    cap=shape.cap, datatype=shape.datatype) for p in pieces]
                if shape in cell.shapes:
                    cell.shapes.remove(shape)
                cell.shapes.extend(new_shapes)
                if len(new_shapes) == 1:
                    self.selected = ("shape", new_shapes[0])
                else:
                    self.selected = None
                    self.selected_multi = [("shape", s) for s in new_shapes]
                self.on_mode_status(f"deleted segment -- path split into {len(new_shapes)} piece(s)")
        elif kind == "shape":
            _, shape = self.selected
            if shape in cell.shapes:
                self.checkpoint()
                cell.shapes.remove(shape)
            self.selected = None
        elif kind == "sref":
            _, shape = self.selected
            if shape in cell.srefs:
                self.checkpoint()
                cell.srefs.remove(shape)
            self.selected = None
        elif kind == "aref":
            _, shape = self.selected
            if shape in cell.arefs:
                self.checkpoint()
                cell.arefs.remove(shape)
            self.selected = None
        elif kind in ("sref_label", "sref_reftext"):
            # Delete on a ref-des selection clears the ref designator
            # (and any baked Text for it), not the instance.
            _, ref = self.selected
            self.checkpoint()
            if kind == "sref_reftext":
                child = self.library.cells.get(ref.cell_name)
                if child is not None:
                    child.shapes = [sh for sh in child.shapes
                                    if not (isinstance(sh, Text) and sh.text == ref.label)]
            ref.label = ""
            ref.label_offset = (0, 0)
            self.selected = None
        self.redraw()
        self._after_edit()

    def smash_selected(self):
        """Explode the currently selected ARef back into individual
        SRefs, one per array position, and select the new SRefs as a
        window-selected group -- used by the SMASH command and Edit >
        Smash Selected to ARef. Returns True if something was smashed,
        False if the current selection isn't a single ARef (a
        window-selected group, a plain SRef/shape, or nothing)."""
        if self.draw_mode != "select":
            return False
        if self.selected is None or self.selected[0] != "aref":
            return False
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return False
        _, ref = self.selected
        self.checkpoint()
        new_srefs = cell.smash_aref(ref)
        self.selected = None
        self.selected_multi = [("sref", s) for s in new_srefs]
        self._after_edit()
        return True

    def merge_selected(self):
        """Merge the window-selected group of same-layer Polygon/
        Rectangle shapes into a single Polygon on that layer, wherever
        they touch or overlap -- the MERGE command / Edit > Merge
        Selected.... Uses hlayout.core.maskops' shapely-backed union,
        the same machinery Tools > Mask Operations...' OR runs, just
        scoped to a hand-picked set of shapes instead of a whole
        layer.

        Returns True if the selection merged into one polygon. Returns
        False (no error, selection left alone) if the selection isn't
        at least two Polygon/Rectangle shapes -- a single shape, a
        vertex/edge, an SRef/ARef, or nothing at all. Raises
        GeometryError (left for the caller to show) if the shapes
        selected: are not all on the same layer; don't actually touch
        or overlap, so there's nothing to merge; or shapely isn't
        installed.

        A merge that would leave a hole (e.g. an annular selection)
        collapses that hole the same way every other mask-op result
        in this tool does -- see hlayout.core.maskops.shapely_to_polygons
        and its _close_holes() helper for why (this tool's Polygon
        shape, like GDSII's own boundary record, has no native
        "hole" concept)."""
        if self.draw_mode != "select":
            return False
        if len(self.selected_multi) < 2:
            return False
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return False
        shapes = []
        for kind, shape in self.selected_multi:
            if kind != "shape" or not isinstance(shape, (Polygon, Rectangle)):
                return False
            shapes.append(shape)
        layers = {s.layer for s in shapes}
        if len(layers) != 1:
            raise GeometryError(
                "selected shapes are on different layers -- MERGE only "
                "combines shapes that are already on the same layer"
            )
        layer = shapes[0].layer
        datatype = shapes[0].datatype
        union = layer_to_shapely(shapes)
        if union.is_empty:
            return False
        if union.geom_type != "Polygon":
            raise GeometryError(
                "selected shapes don't touch or overlap -- nothing to merge "
                "(MERGE only combines shapes that share at least an edge or area)"
            )
        new_polys = shapely_to_polygons(union, layer, datatype=datatype)
        if not new_polys:
            return False
        self.checkpoint()
        for s in shapes:
            if s in cell.shapes:
                cell.shapes.remove(s)
        cell.shapes.extend(new_polys)
        self.selected = None
        # Exactly one polygon in practice (union.geom_type == "Polygon"
        # was just checked above), but select via the general list form
        # -- same convention smash_selected()/delete_selected() use for
        # a result that replaces one selection with a new group.
        self.selected_multi = [("shape", p) for p in new_polys]
        self._after_edit()
        return True

    def _selected_groupable_items(self):
        """The current selection as a list of ("shape"/"sref"/"aref",
        obj) tuples -- window group or single object, vertex/edge
        selections dropped. Shared by create_cell_from_selection() and
        start_cell_from_selection()."""
        items = list(self.selected_multi)
        if not items and self.selected is not None and self.selected[0] in ("shape", "sref", "aref"):
            items = [self.selected]
        return [it for it in items if it[0] in ("shape", "sref", "aref")]

    def start_cell_from_selection(self, name, replace=False):
        """Enter the click-to-set-origin step of Create Cell from
        Selection: stash the current selection, `name`, and whether an
        existing same-named cell should be replaced, then switch to
        "cell_origin" mode so the next canvas click picks the point that
        becomes the new cell's local (0, 0) -- rather than typing
        coordinates. Returns True if a valid selection was captured and
        the mode entered, False (nothing changed) if the selection can't
        become a cell. Esc (cancel_draw()) aborts and restores the
        selection; the click itself is handled in _on_click()."""
        if self.draw_mode != "select":
            return False
        items = self._selected_groupable_items()
        if not items:
            return False
        self._pending_cell_name = name
        self._pending_cell_items = items
        self._pending_cell_replace = replace
        self.set_mode("cell_origin")
        return True

    def create_cell_from_selection(self, name, origin, replace=False):
        """Make a new named cell out of the current selection -- draw or
        place geometry, window-select it, and turn it into a reusable
        library cell -- the classic "draw it, window it, name it, pick
        an origin, and it's a cell" Calma GDSII workflow (a bondpad or
        SMD land pattern is the typical use).

        Every selected shape/SRef/ARef is moved (not copied) out of the
        current cell and into a brand-new cell called `name`, with its
        geometry re-based so that `origin` (DBU, in the *current* cell's
        coordinates) becomes the new cell's local (0, 0) -- the same
        "pick the origin" step Calma's version has. To leave the design
        looking the same as before, the current cell then gets a fresh
        SRef instance of the new cell placed at `origin`, which becomes
        the new selection -- so this reads as "wrap the selection into
        a cell", not "delete what I had and make an empty cell".

        If a cell called `name` already exists: with replace=False this
        raises CellError (the caller offers a Replace prompt); with
        replace=True the existing cell's contents are cleared and
        rebuilt from the selection *in place* -- the Cell object is
        kept, so every SRef/ARef already pointing at `name` stays valid
        and just switches to the new geometry (updating a footprint
        definition everywhere it's used).

        Returns True if a cell was created/replaced. Returns False
        (selection left alone) if nothing suitable is selected -- a
        single vertex/edge, or nothing at all."""
        if self.draw_mode != "select":
            return False
        items = self._selected_groupable_items()
        if not items:
            return False
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return False

        existing = self.library.cells.get(name)
        if existing is not None:
            if not replace:
                raise CellError(f"cell {name!r} already exists")
            if name == self.cell_name:
                raise CellError(
                    f"can't replace {name!r} -- it's the cell you're editing")

        # Cycle guard -- for BOTH new and replaced cells, checked before
        # any mutation so a rejected attempt leaves the design intact.
        # The wrapper cell `name` ends up placed inside the current cell
        # and containing every selected instance; neither hop may close
        # a loop in the cell hierarchy (which would later crash redraw /
        # save via cell_bbox()'s cycle detection).
        for kind, obj in items:
            if kind not in ("sref", "aref"):
                continue
            t = obj.cell_name
            if (t == name or t == self.cell_name
                    or self.library.would_create_cycle(self.cell_name, t)
                    or (name in self.library.cells
                        and self.library.would_create_cycle(name, t))):
                raise CellError(
                    f"that selection can't be wrapped into {name!r} -- the "
                    f"instance of {t!r} it contains would make the cell "
                    "hierarchy cyclic")

        self.checkpoint()
        if existing is not None:
            target = existing
            target.shapes.clear()
            target.srefs.clear()
            target.arefs.clear()
        else:
            target = self.library.new_cell(name)
        ox, oy = origin
        for kind, obj in items:
            source_list = {"shape": cell.shapes, "sref": cell.srefs, "aref": cell.arefs}[kind]
            dest_list = {"shape": target.shapes, "sref": target.srefs, "aref": target.arefs}[kind]
            if obj in source_list:
                source_list.remove(obj)
            snapshot = _geom_snapshot(kind, obj)
            _apply_translate(obj, snapshot, -ox, -oy)
            dest_list.append(obj)

        new_ref = cell.add_sref(name, origin)
        self.selected = ("sref", new_ref)
        self.selected_multi = []
        self._after_edit()
        return True

    def move_selected(self, dx, dy):
        """Move the current selection by (dx, dy) DBU. Works for a whole
        shape or cell instance ("shape"/"sref" selections), a single
        vertex or edge, or an entire window-selected group -- used by
        the MOVE command. Returns True if something was moved, False if
        nothing is selected."""
        if self.draw_mode != "select":
            return False
        if self.selected_multi:
            movers, carried, bond_att = self._group_carry(self.selected_multi)
            self.checkpoint()
            for kind, shape in movers:
                snapshot = _geom_snapshot(kind, shape)
                _apply_translate(shape, snapshot, dx, dy)
            for a, snap in carried:
                _apply_translate(a, snap, dx, dy)
            _apply_attachments(bond_att, dx, dy)
            self._after_edit()
            return True
        if self.selected is None:
            return False
        self.checkpoint()
        kind = self.selected[0]
        if kind == "sref_label":
            _, ref = self.selected
            ox, oy = ref.label_offset
            ref.label_offset = (int(round(ox + dx)), int(round(oy + dy)))
        elif kind == "sref_reftext":
            _, ref = self.selected
            baked = self._refdes_baked_shape(ref)
            if baked is not None:
                ldx, ldy = self._parent_delta_to_local(ref, dx, dy)
                ox, oy = baked.origin
                baked.origin = (int(round(ox + ldx)), int(round(oy + ldy)))
        elif kind == "vertex":
            _, shape, idx = self.selected
            px, py = shape.points[idx]
            pts = list(shape.points)
            pts[idx] = (int(round(px + dx)), int(round(py + dy)))
            shape.points = pts
        elif kind == "edge":
            _, shape, (i, j) = self.selected
            pts = list(shape.points)
            pxi, pyi = pts[i]
            pxj, pyj = pts[j]
            pts[i] = (int(round(pxi + dx)), int(round(pyi + dy)))
            pts[j] = (int(round(pxj + dx)), int(round(pyj + dy)))
            shape.points = pts
        else:
            _, shape = self.selected
            snapshot = _geom_snapshot(kind, shape)
            _apply_translate(shape, snapshot, dx, dy)
        self._after_edit()
        return True

    def rotate_selected(self, angle_deg):
        if self._carry is not None:
            ref = self._carry["ref"]
            ref.rotation = (float(ref.rotation) + angle_deg) % 360
            self._carry_to(*(self._last_mouse_dbu or self._carry_centre()))
            self.redraw()
            return True
        """Rotate the current selection by angle_deg degrees (counter-
        clockwise, in DBU/world space) about its own origin/centroid.
        A "shape" selection (Polygon/Rectangle/Path) rotates its points
        about their centroid; a Text shape rotates about its origin by
        adjusting its .rotation field; an "sref" (cell instance) rotates
        about its origin by adjusting its .rotation field. Vertex/edge
        selections can't be meaningfully rotated on their own and are
        rejected. A window-selected group rotates each member about its
        own centroid/origin, not the group's combined centroid. Returns
        True if something was rotated, False otherwise."""
        if self.draw_mode != "select":
            return False
        if self.selected_multi:
            self.checkpoint()
            for kind, shape in self.selected_multi:
                if kind in ("sref", "aref") or isinstance(shape, (SRef, ARef)):
                    shape.rotation = (shape.rotation + angle_deg) % 360.0
                elif isinstance(shape, Text):
                    shape.rotation = (shape.rotation + angle_deg) % 360.0
                else:
                    shape.points = _apply_rotate(shape.points, angle_deg)
            self._after_edit()
            return True
        if self.selected is None:
            return False
        kind = self.selected[0]
        if kind in ("vertex", "edge", "sref_label", "sref_reftext"):
            self.on_mode_status("select a whole shape or cell instance to rotate")
            return False
        self.checkpoint()
        _, shape = self.selected
        if kind in ("sref", "aref") or isinstance(shape, (SRef, ARef)):
            shape.rotation = (shape.rotation + angle_deg) % 360.0
        elif isinstance(shape, Text):
            shape.rotation = (shape.rotation + angle_deg) % 360.0
        else:
            shape.points = _apply_rotate(shape.points, angle_deg)
        self._after_edit()
        return True

    def nudge_selected(self, ddx, ddy):
        """Arrow keys (Select mode only): move the current selection by
        (ddx, ddy) DBU -- one grid unit in the pressed direction,
        regardless of whether Snap to grid is on (that toggle only
        affects mouse clicks/drags; a keyboard nudge always steps a full
        grid unit). Moves whatever a mouse drag would move for the same
        selection: a window-selected group or a whole shape/cell
        instance translates outright; a vertex/edge reshapes the shape
        (promoting a Rectangle to a Polygon first, same as dragging one
        does -- see _promote_rect_to_polygon()); a floated ref-des
        label/baked Text handle moves relative to its part. A single
        keypress only ever moves along one axis, so a reshaped vertex or
        an edge kept to its own normal (Ortho/45, same rule
        _on_drag_motion() applies) is automatically orthogonal -- no
        separate constraint needed here. Returns True if something
        moved, False if nothing is selected or the current tool isn't
        Select.

        Wire-bond items move as a bond, not as loose copper: a selected
        bond finger / jumper land takes the wires ending on it (Move Bond
        Finger), a bond-end disc moves that end of its bond (Move Wire
        Bond, the span checked against the bond rules) and a bond wire
        takes both its discs. In Edit > Move Wire Bond / Move Bond Finger,
        once the end or finger is picked, each press steps it one grid
        unit (the pick follows, so keep pressing)."""
        if self.draw_mode in ("move_bond", "move_finger"):
            return self._nudge_tool_grab(ddx, ddy)
        if self.draw_mode != "select":
            return False
        if not self.selected_multi and self.selected is not None \
                and self.selected[0] == "shape":
            done = self._nudge_bond_item(self.selected[1], ddx, ddy)
            if done is not None:
                return done
        if self.selected_multi:
            # a die in the group takes its wire bonds and fingers, a finger
            # the ends of its bonds -- as a drag does
            movers, carried, bond_att = self._group_carry(self.selected_multi)
            self.checkpoint()
            for kind, shape in movers:
                _apply_translate(shape, _geom_snapshot(kind, shape), ddx, ddy)
            for a, snap in carried:
                _apply_translate(a, snap, ddx, ddy)
            _apply_attachments(bond_att, ddx, ddy)
            self._after_edit()
            return True
        if self.selected is None:
            return False
        kind = self.selected[0]
        carried = self._fanout_of([self.selected[1]]) if kind == "sref" else []
        self.checkpoint()
        if kind == "sref_label":
            _, ref = self.selected
            ox, oy = ref.label_offset
            ref.label_offset = (int(round(ox + ddx)), int(round(oy + ddy)))
        elif kind == "sref_reftext":
            _, ref = self.selected
            baked = self._refdes_baked_shape(ref)
            if baked is None:
                return False
            ldx, ldy = self._parent_delta_to_local(ref, ddx, ddy)
            ox, oy = baked.origin
            baked.origin = (int(round(ox + ldx)), int(round(oy + ldy)))
        elif kind == "vertex":
            _, shape, idx = self.selected
            if isinstance(shape, Rectangle):     # becomes a free quad, same as a drag
                shape = self._promote_rect_to_polygon(shape)
                self.selected = ("vertex", shape, idx)
            pts = list(shape.points)
            ox, oy = pts[idx]
            pts[idx] = (int(round(ox + ddx)), int(round(oy + ddy)))
            shape.points = pts
        elif kind == "edge":
            _, shape, (i, j) = self.selected
            if isinstance(shape, Rectangle):     # becomes a free quad, same as a drag
                shape = self._promote_rect_to_polygon(shape)
                self.selected = ("edge", shape, (i, j))
            attached = self._via_attachments(shape, (i, j))   # the via goes too, as in a drag
            pts = list(shape.points)
            oxi, oyi = pts[i]
            oxj, oyj = pts[j]
            edx, edy = ddx, ddy
            if self.ortho_enabled:
                evx, evy = oxj - oxi, oyj - oyi
                elen2 = evx * evx + evy * evy
                if elen2:
                    t = (ddx * evx + ddy * evy) / elen2
                    edx = ddx - t * evx
                    edy = ddy - t * evy
            pts[i] = (int(round(oxi + edx)), int(round(oyi + edy)))
            pts[j] = (int(round(oxj + edx)), int(round(oyj + edy)))
            shape.points = pts
            _apply_attachments(attached, int(round(edx)), int(round(edy)))
            if any(a[0] == "shape" for a in attached):
                self._vias_moved()
        else:
            _, shape = self.selected
            _apply_translate(shape, _geom_snapshot(kind, shape), ddx, ddy)
            for a, snap in carried:         # a bare die's bonds and fingers
                _apply_translate(a, snap, ddx, ddy)
        self._after_edit()
        return True

    def _no_reshape(self, shape) -> bool:
        """Shapes a vertex or edge drag must not reshape: anything on the
        bond layer (a bond's end disc -- a 16-sided circle 0.1 mm across,
        so a click near a bond end used to catch one of its vertices and
        drag it out into a long thin spike) and a small round land (a bond
        finger: many vertices, under 1 mm). A click there picks the whole
        shape instead (and _bond_pick() what the disc lands on)."""
        blay = self._bond_layer_no()
        if blay is not None and shape.layer == blay:
            return True
        if isinstance(shape, Polygon) and len(shape.points) >= 12:
            x0, y0, x1, y1 = shape.bbox()
            return x1 - x0 <= 1000 and y1 - y0 <= 1000
        return False

    def _is_bond(self, shape) -> bool:
        """A wire bond's wire: a two-point Path on the bond layer."""
        blay = self._bond_layer_no()
        return (blay is not None and isinstance(shape, Path) and shape.layer == blay
                and len(shape.points) == 2)

    def _group_carry(self, items):
        """A window-selected group about to move: (movers, carried,
        bond_att). Wire-bond items never move as loose shapes -- a bond
        wire or end disc in the group dragged on its own pulled its die end
        off the die pad. They move with what they are attached to: a die in
        the group takes its bonds and fingers (``carried``, as
        _fanout_of()), a bond finger in the group the ends of its bonds and
        their discs (``bond_att``, _apply_attachments() form)."""
        wl = self._wire_bond_layers()
        movers = [(k, s) for k, s in items if not (k == "shape" and s.layer in wl)]
        in_group = {id(s) for _k, s in movers}
        carried = [(a, snap) for a, snap in self._fanout_of(
            [s for k, s in movers if k == "sref"]) if id(a) not in in_group]
        taken = {id(a) for a, _snap in carried} | in_group
        bond_att = []
        for k, s in movers:
            if k != "shape":
                continue
            for att in self._bond_attachments(s):
                if id(att[1]) not in taken:
                    bond_att.append(att)
                    taken.add(id(att[1]))
        return movers, carried, bond_att

    def _bond_land_end(self, bond):
        """The substrate end of a die-to-substrate bond wire (the end not on
        a die pad), or None for a jumper / a bond not on a die."""
        try:
            from ..scripting.fanout import _xf, die_pads
            br = load_bond_rules(self.library)
            pl = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
        except Exception:
            return None
        cell = self.library.cells.get(self.cell_name)
        if not pl or cell is None:
            return None
        pads = []
        for r in cell.srefs:
            if r.label:
                f = _xf(r)
                pads += [f(v) for v in die_pads(self.library, r.cell_name, pl).values()]
        on = [any(abs(p[0] - w[0]) <= 2 and abs(p[1] - w[1]) <= 2 for w in pads)
              for p in bond.points]
        if on[0] and not on[1]:
            return tuple(bond.points[1])
        if on[1] and not on[0]:
            return tuple(bond.points[0])
        return None

    def _bond_pick(self, kind, shape):
        """A click on a bond's end disc picks what the bond lands on: the
        bond finger under it (it moves with its bonds), else the die whose
        pad it sits on -- so a drag or arrow there never pulls one bond
        end off on its own. A disc on bare substrate stays picked (it moves
        its bond end). A click on a die bond's WIRE picks what its
        substrate end lands on the same way (the finger, else that end's
        disc): dragging the whole wire pulled its die end off the pad."""
        blay = self._bond_layer_no()
        if kind == "shape" and blay is not None and self._is_bond(shape):
            land = self._bond_land_end(shape)
            cell = self.library.cells.get(self.cell_name)
            if land is not None and cell is not None:
                disc = next((d for d in cell.shapes if d.layer == blay and not self._is_bond(d)
                             and hasattr(d, "bbox")
                             and abs((d.bbox()[0] + d.bbox()[2]) / 2.0 - land[0]) <= 2
                             and abs((d.bbox()[1] + d.bbox()[3]) / 2.0 - land[1]) <= 2), None)
                if disc is not None:
                    return self._bond_pick("shape", disc)
            return kind, shape
        if kind != "shape" or blay is None or shape.layer != blay or self._is_bond(shape):
            return kind, shape
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return kind, shape
        x0, y0, x1, y1 = shape.bbox()
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        try:
            from ..io.techfile import load_route_rules
            rr = load_route_rules(self.library)
            route = {int(rr.get("layer_a", -1)), int(rr.get("layer_b", -1))}
        except Exception:
            route = set()
        best = None
        for f in cell.shapes:
            if f.layer in route and isinstance(f, (Rectangle, Polygon)) \
                    and not getattr(f, "pin", ""):
                b = f.bbox()
                if b[0] <= cx <= b[2] and b[1] <= cy <= b[3]:
                    a = (b[2] - b[0]) * (b[3] - b[1])
                    if best is None or a < best[0]:
                        best = (a, f)
        if best is not None:
            return "shape", best[1]
        for r in cell.srefs:
            if not r.label:
                continue
            try:
                b = self.library.cell_bbox(r.cell_name)
                pts = [sref_transform(r)(p) for p in ((b[0], b[1]), (b[2], b[3]))]
            except Exception:
                continue
            if min(p[0] for p in pts) <= cx <= max(p[0] for p in pts) and \
                    min(p[1] for p in pts) <= cy <= max(p[1] for p in pts):
                a = abs((pts[1][0] - pts[0][0]) * (pts[1][1] - pts[0][1]))
                if best is None or a < best[0]:
                    best = (a, r)
        if best is not None:
            return "sref", best[1]
        return kind, shape

    def _bond_attachments(self, shape) -> list:
        """What a dragged wire-bond item carries, in _apply_attachments()
        form: a bond finger the ends of the bonds on it and their discs; a
        bond wire its two discs; a disc its bond's end. [] for anything
        else."""
        blay = self._bond_layer_no()
        cell = self.library.cells.get(self.cell_name)
        if blay is None or cell is None or not hasattr(shape, "points"):
            return []
        bonds = [b for b in cell.shapes if self._is_bond(b) and b is not shape]
        discs = [d for d in cell.shapes if d.layer == blay and not self._is_bond(d)
                 and d is not shape]

        def disc_at(p):
            for d in discs:
                b = d.bbox()
                if abs((b[0] + b[2]) / 2.0 - p[0]) <= 2 and abs((b[1] + b[3]) / 2.0 - p[1]) <= 2:
                    return d
            return None
        out = []
        if self._is_bond(shape):
            for p in shape.points:
                d = disc_at(p)
                if d is not None:
                    out.append(("shape", d, _geom_snapshot("shape", d), None))
            return out
        x0, y0, x1, y1 = shape.bbox()
        if shape.layer == blay:                       # a disc: its bond's end
            c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            for b in bonds:
                for k, p in enumerate(b.points):
                    if abs(p[0] - c[0]) <= 2 and abs(p[1] - c[1]) <= 2:
                        out.append(("end", b, list(b.points), k))
            return out
        if getattr(shape, "pin", "") or not isinstance(shape, (Rectangle, Polygon)):
            return []
        # only a bond finger / jumper land carries bond ends: copper on a
        # routing conductor, finger-sized -- not the substrate outline, a
        # keep-out or a big conductor area, which would drag every bond
        # whose end lies anywhere inside its box
        try:
            from ..io.techfile import load_route_rules
            from ..scripting.fanout import is_finger
            rr = load_route_rules(self.library)
            route = {int(rr.get("layer_a", -1)), int(rr.get("layer_b", -1))} - {-1}
        except Exception:
            return []
        if not is_finger(shape, route):
            return []
        from ..scripting.fanout import FINGER_MAX_AREA
        if (x1 - x0) * (y1 - y0) > FINGER_MAX_AREA:
            return []
        for b in bonds:                               # a finger: its bonds' ends
            ks = [k for k, p in enumerate(b.points)
                  if x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1]
            if len(ks) != 1:
                continue                              # a bond doesn't start and end on one finger
            k = ks[0]
            out.append(("end", b, list(b.points), k))
            d = disc_at(b.points[k])
            if d is not None:
                out.append(("shape", d, _geom_snapshot("shape", d), None))
        return out

    def _bond_session(self):
        hooks = getattr(self, "hybrid_hooks", None)
        return None if hooks is None else hooks.session

    #: bond wires (chip and header bonds) are drawn this many times their
    #: real diameter -- display only
    WIRE_DRAW_FACTOR = 2.0

    def _sli_end_near(self, pt, px: float = 10.0):
        """The SLI end (x, y) within ``px`` screen pixels of ``pt``, or None."""
        data = self.sli_last
        if data is None and self.sli_provider is not None:
            try:
                data = self.sli_provider()          # SLIs hidden: work them out anyway
            except Exception:
                data = None
        data = data or {}
        tol = px / max(self.scale, 1e-9)
        best = None
        for n in data.get("nets") or []:
            for x0, y0, x1, y1 in n.get("segments") or []:
                for e in ((x0, y0), (x1, y1)):
                    d = math.hypot(e[0] - pt[0], e[1] - pt[1])
                    if d <= tol and (best is None or d < best[0]):
                        best = (d, (e[0], e[1]))
        return None if best is None else best[1]

    def _wire_px(self) -> float:
        """On-screen width of a bond wire (WIRE_DRAW_FACTOR x the Wire
        Bonds tab's wire width, at least 2 px): SLIs are drawn as thick."""
        try:
            w = float(load_bond_rules(self.library)["width"])
        except Exception:
            w = 0.0
        return max(2.0, self.WIRE_DRAW_FACTOR * w * self.scale)

    def _wire_bond_layers(self) -> set:
        """The chip-bond layer (Wire Bonds tab) and a header-bond layer (a
        layer named for header / package / pin bonds -- where Bond Header
        Pins draws)."""
        out = set()
        b = self._bond_layer_no()
        if b is not None:
            out.add(b)
        try:
            for n in range(len(self.library.layers)):
                nm = (self.library.layers[n].name or "").lower()
                if "bond" in nm and ("header" in nm or "package" in nm or "pin" in nm):
                    out.add(n)
        except Exception:
            pass
        return out

    def _bond_layer_no(self):
        try:
            lay = int(load_bond_rules(self.library)["layer"])
        except Exception:
            return None
        return lay if lay >= 0 else None

    def _nudge_failed(self, what, err):
        self.on_mode_status(f"{what}: {err}")
        return False

    def _nudge_tool_grab(self, ddx, ddy):
        """Arrow keys in Move Wire Bond / Move Bond Finger: step the picked
        bond end / finger one grid unit and keep it picked."""
        from ..core.errors import LayoutError
        session = self._bond_session()
        if session is None:
            return False
        what = "Move Wire Bond" if self.draw_mode == "move_bond" else "Move Bond Finger"
        if not self._pending_points:
            self.on_mode_status(f"{what}: click the {'bond end' if self.draw_mode == 'move_bond' else 'bond finger'} "
                                f"first -- then the arrow keys step it one grid unit")
            return False
        grab = self._pending_points[0]
        try:
            if self.draw_mode == "move_bond":
                found = self._find_bond_to_move(grab)
                if found is None:
                    return self._nudge_failed(what, "no wire bond there")
                _fixed, end = found
                to = (end[0] + ddx, end[1] + ddy)
                _f, new_end = session.move_wire_bond(end, to, cell_name=self.cell_name)
                self._pending_points = [tuple(new_end)]
                msg = f"bond end at {tuple(new_end)}"
            else:
                pad = self.hybrid_hooks.finger_at(grab)
                if pad is None:
                    return self._nudge_failed(what, "no bond finger there")
                x0, y0, x1, y1 = pad.bbox()
                c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
                to = (c[0] + ddx, c[1] + ddy)
                r = session.move_bond_finger(c, to, cell_name=self.cell_name,
                                             tol=self.hybrid_hooks._tol())
                self._pending_points = [to]
                msg = f"finger {r['pad']} at {r['to']}"
                if r["warnings"]:
                    msg += " -- " + "; ".join(r["warnings"])
                if not r["on_trace"]:
                    msg += " -- now off its trace: reroute the net"
        except LayoutError as e:
            return self._nudge_failed(what, e)
        self._after_edit()
        self.on_mode_status(f"{what}: {msg} -- arrows step again, click to drop it, Esc stops")
        return True

    def _nudge_bond_item(self, shape, ddx, ddy):
        """Arrow nudge of a selected wire-bond item (see nudge_selected()):
        True / False when it was one, None when it is ordinary copper."""
        from ..core.errors import LayoutError
        session = self._bond_session()
        cell = self.library.cells.get(self.cell_name)
        if session is None or cell is None:
            return None
        blay = self._bond_layer_no()
        bonds = [] if blay is None else [
            sh for sh in cell.shapes
            if isinstance(sh, Path) and sh.layer == blay and len(sh.points) == 2]
        if not bonds:
            return None
        try:
            if shape.layer == blay and isinstance(shape, Path) and len(shape.points) == 2:
                land = self._bond_land_end(shape)
                if land is not None:
                    # a die bond: its substrate end moves (with its finger)
                    # -- never the die end, which would leave the pad
                    pad, _pid = session._hybrid_pad_at(cell, land, 0.0)
                    if pad is not None:
                        x0, y0, x1, y1 = pad.bbox()
                        c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
                        session.move_bond_finger(c, (c[0] + ddx, c[1] + ddy),
                                                 cell_name=self.cell_name)
                    else:
                        session.move_wire_bond(land, (land[0] + ddx, land[1] + ddy),
                                               cell_name=self.cell_name)
                    self._after_edit()
                    return True
                # a jumper: the wire and both its discs
                (ax, ay), (bx, by) = shape.points
                found = session.find_wire_bond(((ax + bx) / 2.0, (ay + by) / 2.0),
                                               cell_name=self.cell_name)
                balls = found[1] if found is not None and found[0] is shape else []
                self.checkpoint()
                for sh in [shape, *balls]:
                    _apply_translate(sh, _geom_snapshot("shape", sh), ddx, ddy)
                self._after_edit()
                return True
            x0, y0, x1, y1 = shape.bbox()
            c = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            if shape.layer == blay:
                # a bond-end disc: that end of its bond moves
                session.move_wire_bond(c, (c[0] + ddx, c[1] + ddy), cell_name=self.cell_name)
                self._after_edit()
                return True
            on_it = any(x0 - 1 <= ex <= x1 + 1 and y0 - 1 <= ey <= y1 + 1
                        for sh in bonds for ex, ey in sh.points)
            if not on_it or not isinstance(shape, (Rectangle, Polygon)):
                return None
            pad, _pid = session._hybrid_pad_at(cell, c, 0.0)
            if pad is not shape:
                return None
            # a bond finger / jumper land: its wires follow
            r = session.move_bond_finger(c, (c[0] + ddx, c[1] + ddy), cell_name=self.cell_name)
        except LayoutError as e:
            return self._nudge_failed("Move", e)
        self._after_edit()
        msg = f"finger {r['pad']} at {r['to']}"
        if r["warnings"]:
            msg += " -- " + "; ".join(r["warnings"])
        if not r["on_trace"]:
            msg += " -- now off its trace: reroute the net"
        self.on_mode_status(msg)
        return True

    def copy_selected(self, dx, dy):
        """Duplicate the current selection into the same cell, offsetting
        the new copy by (dx, dy) DBU from the original, and select the
        copy -- used by both the COPY command and the Edit > Copy...
        dialog. A single vertex/edge can't be meaningfully copied on its
        own and is rejected, same as rotate_selected(). A window-selected
        group is copied as a whole, offsetting and reselecting every
        copy. Returns True if something was copied, False if nothing is
        selected."""
        if self.draw_mode != "select":
            return False
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return False
        if self.selected_multi:
            self.checkpoint()
            new_selection = []
            for kind, shape in self.selected_multi:
                new_shape = copy.deepcopy(shape)
                snapshot = _geom_snapshot(kind, new_shape)
                _apply_translate(new_shape, snapshot, dx, dy)
                if kind == "sref" or isinstance(new_shape, SRef):
                    cell.srefs.append(new_shape)
                    new_selection.append(("sref", new_shape))
                elif kind == "aref" or isinstance(new_shape, ARef):
                    cell.arefs.append(new_shape)
                    new_selection.append(("aref", new_shape))
                else:
                    cell.shapes.append(new_shape)
                    new_selection.append(("shape", new_shape))
            self.selected_multi = new_selection
            self._after_edit()
            return True
        if self.selected is None:
            return False
        kind = self.selected[0]
        if kind in ("vertex", "edge", "sref_label", "sref_reftext"):
            self.on_mode_status("select a whole shape or cell instance to copy")
            return False
        self.checkpoint()
        _, shape = self.selected
        new_shape = copy.deepcopy(shape)
        snapshot = _geom_snapshot(kind, new_shape)
        _apply_translate(new_shape, snapshot, dx, dy)
        if kind == "sref" or isinstance(new_shape, SRef):
            cell.srefs.append(new_shape)
            self.selected = ("sref", new_shape)
        elif kind == "aref" or isinstance(new_shape, ARef):
            cell.arefs.append(new_shape)
            self.selected = ("aref", new_shape)
        else:
            cell.shapes.append(new_shape)
            self.selected = ("shape", new_shape)
        self._after_edit()
        return True

    def _after_edit(self):
        self.redraw()
        if self.on_edit:
            self.on_edit()
        # Properties (layer/width/etc.) can change even when the
        # selection object itself doesn't (Edit Selected... changing a
        # path's width, a drag moving a shape's coordinates, ...), so
        # the Properties panel needs a refresh here too, not just when
        # the selection changes.
        self.on_select()

    # --- rubber-band preview ---------------------------------------------
    def _update_preview(self, mouse_x, mouse_y):
        self.delete("preview")
        if not self._pending_points:
            return
        if self.draw_mode == "rect" and len(self._pending_points) == 1:
            x0, y0 = self._pending_points[0]
            p0 = self.to_px(x0, y0)
            p1 = self.to_px(mouse_x, mouse_y)
            self.create_rectangle(*p0, *p1, outline="#00d0ff", dash=(3, 2), tags="preview")
        elif self.draw_mode == "circle" and len(self._pending_points) == 1:
            cx, cy = self._pending_points[0]
            p0 = self.to_px(cx, cy)
            dx, dy = mouse_x - cx, mouse_y - cy
            r_px = ((dx * dx + dy * dy) ** 0.5) * self.scale
            self.create_oval(p0[0] - r_px, p0[1] - r_px, p0[0] + r_px, p0[1] + r_px,
                              outline="#00d0ff", dash=(3, 2), tags="preview")
            self.create_oval(p0[0] - 2, p0[1] - 2, p0[0] + 2, p0[1] + 2, fill="#00d0ff",
                              outline="", tags="preview")
        elif self.draw_mode == "measure" and len(self._pending_points) == 1:
            x0, y0 = self._pending_points[0]
            self._draw_measure_overlay(x0, y0, mouse_x, mouse_y, tag="preview")
        elif self.draw_mode == "wire_bond" and len(self._pending_points) == 1:
            x0, y0 = self._pending_points[0]
            self._draw_wire_bond_overlay(x0, y0, mouse_x, mouse_y, tag="preview")
        elif self.draw_mode in ("xover2", "xbond") and len(self._pending_points) == 1:
            x0, y0 = self._pending_points[0]
            if self.draw_mode == "xbond":
                self._draw_wire_bond_overlay(x0, y0, mouse_x, mouse_y, tag="preview")
            else:
                a, b = self.to_px(x0, y0), self.to_px(mouse_x, mouse_y)
                self.create_line(*a, *b, fill="#ff9f40", width=4, dash=(6, 3), tags="preview")
                for q in (a, b):
                    self.create_rectangle(q[0] - 5, q[1] - 5, q[0] + 5, q[1] + 5,
                                          outline="#ff9f40", width=2, tags="preview")
        elif self.draw_mode == "move_bond" and len(self._pending_points) == 1:
            self._draw_move_bond_overlay(self._pending_points[0], mouse_x, mouse_y,
                                          tag="preview")
        elif self.draw_mode == "move_sli" and len(self._pending_points) == 1:
            a, b = self.to_px(*self._pending_points[0]), self.to_px(mouse_x, mouse_y)
            self.create_line(*a, *b, fill="#ffe14d", width=2, dash=(5, 3), tags="preview")
            self.create_oval(b[0] - 5, b[1] - 5, b[0] + 5, b[1] + 5, outline="#ffe14d",
                             width=2, tags="preview")
        elif self.draw_mode == "move_finger" and len(self._pending_points) == 1:
            self._draw_move_finger_overlay(self._pending_points[0], mouse_x, mouse_y)
        elif self.draw_mode == "resize_res" and len(self._pending_points) == 1:
            self._draw_resize_res_overlay(self._pending_points[0], mouse_x, mouse_y)
        elif self.draw_mode in ("poly", "path", "route"):
            coords = []
            for p in self._pending_points:
                coords += list(self.to_px(*p))
            corner = self._pad_elbow((mouse_x, mouse_y))
            if corner is not None:
                coords += list(self.to_px(*corner))
            coords += list(self.to_px(mouse_x, mouse_y))

            if self.draw_mode in ("path", "route"):
                # A "ghost" of the actual path width — a faint thick line
                # under the thin centreline — so you can see how wide the
                # path will really be before you commit it. Route uses
                # its own currently-active conductor layer, not the
                # regular draw tools' current_layer.
                width_px = max(1, self.path_width * self.scale)
                cap = tk.ROUND if self.path_cap == "round" else (
                    tk.PROJECTING if self.path_cap == "square" else tk.BUTT)
                layer_n = self._route_active_layer if self.draw_mode == "route" else self.current_layer
                layer = self.library.layers[layer_n]
                ghost_stipple = "gray50" if width_px >= 3 else ""
                self.create_line(*coords, fill=layer.color, width=width_px,
                                  capstyle=cap, joinstyle=tk.ROUND,
                                  stipple=ghost_stipple, tags="preview")

            self.create_line(*coords, fill="#00d0ff", dash=(3, 2), tags="preview")
            for p in self._pending_points:
                px, py = self.to_px(*p)
                self.create_oval(px - 2, py - 2, px + 2, py + 2, fill="#00d0ff",
                                  outline="", tags="preview")
            if self.draw_mode == "poly":
                self._draw_close_guide(mouse_x, mouse_y)

    def _format_distance(self, x0, y0, x1, y1):
        dx, dy = x1 - x0, y1 - y0
        dist = (dx * dx + dy * dy) ** 0.5
        return (f"{dbu_to_mm(dist):.3f} mm  (dx={dbu_to_mm(dx):.3f}, dy={dbu_to_mm(dy):.3f})")

    def _draw_measure_overlay(self, x0, y0, x1, y1, tag):
        """Draw a Measure tool line from (x0, y0) to (x1, y1) DBU plus a
        distance label at its midpoint, tagged `tag` -- "preview" for
        the live line that follows the mouse after the first click (so
        it's cleared/redrawn like every other rubber-band preview), or
        "measure_result" for the final line left on screen once the
        second click lands (cleared by cancel_draw()/the next
        measurement's first click, or any redraw() -- see
        _on_click()'s "measure" branch and cancel_draw())."""
        p0 = self.to_px(x0, y0)
        p1 = self.to_px(x1, y1)
        self.create_line(*p0, *p1, fill="#00d0ff", dash=(3, 2), width=1.5, tags=tag)
        r = self.MEASURE_POINT_RADIUS
        for px, py in (p0, p1):
            self.create_oval(px - r, py - r, px + r, py + r, outline="#00d0ff",
                              width=2, fill="#0d1117", tags=tag)
        label = self._format_distance(x0, y0, x1, y1)
        mx, my = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2 - 12
        # A small backing rectangle behind the text so the label stays
        # legible over the design/grid underneath it -- text_bbox needs
        # the text item to already exist to measure it, so create the
        # text first, size the rectangle to its bbox, then raise the
        # text back above the rectangle.
        text_id = self.create_text(mx, my, text=label, fill="white",
                                    font=("TkDefaultFont", 9), tags=tag)
        bbox = self.bbox(text_id)
        if bbox:
            x0b, y0b, x1b, y1b = bbox
            self.create_rectangle(x0b - 3, y0b - 1, x1b + 3, y1b + 1,
                                   fill="#0d1117", outline="#00d0ff", tags=tag)
            self.tag_raise(text_id)

    def _draw_wire_bond_overlay(self, x0, y0, x1, y1, tag):
        """Rubber-band for the Wire Bond tool after the first click: an
        ``O------O`` figure -- a dashed line with a ring at each end --
        plus the span length, so you can see it against the bond rules'
        min/max before the second click commits it."""
        p0 = self.to_px(x0, y0)
        p1 = self.to_px(x1, y1)
        self.create_line(*p0, *p1, fill="#ffb020", dash=(4, 3), width=1.5, tags=tag)
        r = 5
        for px, py in (p0, p1):
            self.create_oval(px - r, py - r, px + r, py + r, outline="#ffb020",
                              width=2, fill="#0d1117", tags=tag)
        label = self._format_distance(x0, y0, x1, y1)
        mx, my = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2 - 12
        text_id = self.create_text(mx, my, text=label, fill="white",
                                    font=("TkDefaultFont", 9), tags=tag)
        bbox = self.bbox(text_id)
        if bbox:
            x0b, y0b, x1b, y1b = bbox
            self.create_rectangle(x0b - 3, y0b - 1, x1b + 3, y1b + 1,
                                   fill="#0d1117", outline="#ffb020", tags=tag)
            self.tag_raise(text_id)

    def _find_bond_to_move(self, grab):
        """The wire bond nearest DBU point ``grab``: returns
        ``((fixed_x, fixed_y), (moving_x, moving_y))`` -- the endpoint
        that stays put and the one Move Wire Bond would pick up
        (whichever end ``grab`` is closer to) -- or None when no bond
        connector Path on the bond layer lies within the bond rules'
        reach of ``grab``. Mirrors how ScriptingAPI.find_wire_bond() /
        move_wire_bond() locate the bond and choose the end, so the
        preview matches what the second click actually commits."""
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return None
        rules = load_bond_rules(self.library)
        r_layer = int(rules["layer"])
        if r_layer < 0:
            return None                     # no wire-bond layer configured
        reach = float(max(int(rules["pad"]), int(rules["width"]), 1))
        gx, gy = grab
        best, best_d = None, reach
        for s in cell.shapes:
            if not (isinstance(s, Path) and s.layer == r_layer and len(s.points) == 2):
                continue
            (ax, ay), (bx, by) = s.points
            d = _dist_point_to_segment(gx, gy, ax, ay, bx, by)
            if d <= best_d:
                best_d = d
                best = ((ax, ay), (bx, by))
        if best is None:
            return None
        (ax, ay), (bx, by) = best
        if (gx - ax) ** 2 + (gy - ay) ** 2 <= (gx - bx) ** 2 + (gy - by) ** 2:
            return (bx, by), (ax, ay)       # grab nearer A: A moves, B stays
        return (ax, ay), (bx, by)

    def _draw_move_bond_overlay(self, grab, mx, my, tag):
        """Preview for Edit > Move Wire Bond once an end is grabbed: a
        faint line where the bond sits now, and the live O------O it
        would become -- fixed end to the cursor -- so the new span is
        visible against the bond rules' min/max before the second click
        commits it. Draws nothing when the first click wasn't near a
        bond (there's nothing to move)."""
        picked = self._find_bond_to_move(grab)
        if picked is None:
            return
        fixed, moving = picked
        q0, q1 = self.to_px(*fixed), self.to_px(*moving)
        self.create_line(*q0, *q1, fill="#5a5a5a", dash=(2, 3), tags=tag)
        for px, py in (q0, q1):
            self.create_oval(px - 4, py - 4, px + 4, py + 4, outline="#5a5a5a", tags=tag)
        self._draw_wire_bond_overlay(fixed[0], fixed[1], mx, my, tag)

    def _draw_move_finger_overlay(self, grab, mx, my):
        """Live Move Bond Finger preview: the finger at the cursor, each of
        its wires rubber-banded from the far end -- green when it still
        meets the bond rules, red when not -- and the check in the status."""
        hooks = getattr(self, "hybrid_hooks", None)
        if hooks is None:
            return
        try:
            pv = hooks.finger_preview(grab, (mx, my))
        except Exception as e:
            self.on_mode_status(f"Move Bond Finger: {e}")
            return
        ok = not pv["warnings"]
        colour = "#30e060" if ok else "#ff4040"
        x0, y0, x1, y1 = pv["old_box"]
        self.create_rectangle(*self.to_px(x0, y0), *self.to_px(x1, y1), outline="#808080",
                              dash=(2, 3), tags="preview")
        x0, y0, x1, y1 = pv["box"]
        self.create_rectangle(*self.to_px(x0, y0), *self.to_px(x1, y1), outline=colour,
                              width=2, tags="preview")
        for w in pv["wires"]:
            self.create_line(*self.to_px(*w["a"]), *self.to_px(*w["b"]), fill=colour,
                             width=2, tags="preview")
        parts = [f"{r.get('wire') or 'wire'} {r['length_um'] / 1000:.2f} mm" for r in pv["rows"]]
        msg = f"Finger {pv['pad']}: " + (", ".join(parts) or "no wires")
        msg += (" -- OK" if ok else " -- " + "; ".join(pv["warnings"]))
        if not pv["on_trace"]:
            msg += " -- off its trace: reroute the net"
        self.on_mode_status(msg)

    def _draw_resize_res_overlay(self, grab, mx, my):
        """Live Resize Resistor preview: the new body outline and the value
        it gives (R = Rs x L / W) in the status bar."""
        hooks = getattr(self, "hybrid_hooks", None)
        if hooks is None:
            return
        try:
            pv = hooks.resistor_preview(grab, (mx, my))
        except Exception as e:
            self.on_mode_status(f"Resize Resistor: {e}")
            return
        if not pv:
            return
        pts = [self.to_px(*p) for p in pv["outline"]]
        flat = [c for p in pts + [pts[0]] for c in p]
        self.create_line(*flat, fill="#ff9020", width=2, tags="preview")
        self.on_mode_status(pv["text"])

    def _commit_wire_bond(self):
        p0, p1 = self._pending_points
        self._pending_points = []
        self.delete("preview")
        if self.on_commit:
            self.on_commit("wire_bond", self.current_layer, [p0, p1], {})
        self.on_mode_status(self._wire_bond_hint())

    def _commit_del_bond(self):
        pt = self._pending_points[0]
        self._pending_points = []
        self.delete("preview")
        if self.on_commit:
            self.on_commit("del_bond", self.current_layer, [pt], {})
        self.on_mode_status(self._del_bond_hint())

    def _commit_move_bond(self):
        grab, drop = self._pending_points
        self._pending_points = []
        self.delete("preview")
        if self.on_commit:
            self.on_commit("move_bond", self.current_layer, [grab, drop], {})
        self.on_mode_status(self._move_bond_hint())

    def _commit_measure(self):
        (x0, y0), (x1, y1) = self._pending_points
        self._pending_points = []
        self.delete("preview")
        self.delete("measure_result")
        self._draw_measure_overlay(x0, y0, x1, y1, tag="measure_result")
        self.on_mode_status(f"Measure: distance = {self._format_distance(x0, y0, x1, y1)} "
                             f"-- click a new start point to measure again")

    # --- commits: turn pending points into a shape via on_commit ---------
    def _commit_rect(self):
        points = self._pending_points
        self._pending_points = []
        self.delete("preview")
        if self.on_commit:
            self.on_commit("rect", self.current_layer, points, {})

    def _commit_circle(self):
        center, edge = self._pending_points
        self._pending_points = []
        self.delete("preview")
        dx, dy = edge[0] - center[0], edge[1] - center[1]
        radius = max(1, int(round((dx * dx + dy * dy) ** 0.5)))
        if self.on_commit:
            self.on_commit("circle", self.current_layer, [center],
                            {"radius": radius, "segments": self.circle_segments})

    def _commit_poly(self):
        points = self._pending_points
        if len(points) < 3:
            self.on_mode_status("polygon needs at least 3 points")
            return
        self._pending_points = []
        self.delete("preview")
        if self.on_commit:
            self.on_commit("poly", self.current_layer, points, {})

    def _commit_path(self):
        points = self._pending_points
        if len(points) < 2:
            self.on_mode_status("path needs at least 2 points")
            return
        self._pending_points = []
        self.delete("preview")
        target = self._continue_target
        self._continue_target = None
        if target is not None:
            # continue_path() in progress: reuse the original shape's own
            # layer/width/cap (not whatever the toolbar currently shows —
            # this may not be the active draw layer at all) and tell
            # on_commit which shape this new one replaces.
            layer = target.layer
            extra = {"width": target.width,
                     "cap": target.cap.value if hasattr(target.cap, "value") else target.cap,
                     "replace": target}
        else:
            layer = self.current_layer
            extra = {"width": self.path_width, "cap": self.path_cap, "replace": None}
        if self.on_commit:
            self.on_commit("path", layer, points, extra)

    def _commit_route(self):
        """Finish the whole in-progress route (Enter/double-click): commit
        whatever segment is still pending on the active conductor layer
        (if it has at least 2 points -- a lone start point with no
        second click yet commits nothing) and reset back to a fresh
        route starting on route_layer_a next time. Unlike a Space-drop,
        no via is placed here -- this simply ends the route."""
        points = self._pending_points
        self._pending_points = []
        self.delete("preview")
        if len(points) >= 2 and self.on_commit:
            self.on_commit("path", self._route_active_layer, points,
                            {"width": self.path_width, "cap": self.path_cap})
        self._route_active_layer = self.route_layer_a
        if self._reroute_target is not None:
            self._end_reroute()
            self.redraw()
        self.on_mode_status(self._route_hint())

    def _route_drop_via(self, event=None):
        """Space, while routing: commit the segment drawn so far on the
        active conductor layer (if any) *and* drop a via at its last
        point connecting route_layer_a/route_layer_b as one atomic step
        (see on_route_via -- the app wraps both in a single
        Session.batch(), so one Ctrl+Z undoes the whole space-press),
        then continue routing from that same point on the *other*
        conductor layer. Returns "break" so Tk doesn't also treat Space
        as e.g. scrolling the canvas."""
        if self.draw_mode != "route":
            return None
        if not self._pending_points:
            self.on_mode_status("Route: click a start point before dropping a via (Space)")
            return "break"
        last = self._pending_points[-1]
        segment = None
        if len(self._pending_points) >= 2:
            segment = (self._route_active_layer, list(self._pending_points),
                       self.path_width, self.path_cap)
        self.on_route_via(last[0], last[1], self.route_layer_a, self.route_layer_b,
                           self.route_via_cell, segment=segment)
        self._route_active_layer = (
            self.route_layer_b if self._route_active_layer == self.route_layer_a
            else self.route_layer_a
        )
        self._pending_points = [last]
        self.delete("preview")
        self._update_preview(*last)
        self.on_mode_status(self._route_hint())
        return "break"

    def _prompt_text(self):
        pt = self._pending_points[0]
        self._pending_points = []
        text = simpledialog.askstring("Add Text", "Text string:", parent=self)
        if not text:
            return
        height_mm = simpledialog.askfloat("Add Text", "Height (mm):", parent=self,
                                           initialvalue=dbu_to_mm(10), minvalue=dbu_to_mm(1))
        height = mm_to_dbu(height_mm) if height_mm is not None else 10
        if self.on_commit:
            self.on_commit("text", self.current_layer, [pt], {"text": text, "height": height, "font": 0})

    def _prompt_sref(self):
        pt = self._pending_points[0]
        self._pending_points = []
        # Include attached-library cells, not just ones already in the
        # current design -- picking one imports its dependency closure
        # first (see App._on_canvas_commit's "sref" branch, which places
        # via session.place_cell() rather than the lower-level
        # session.sref()).
        if self.on_list_cells is not None:
            names = sorted(set(self.on_list_cells()))
        else:
            names = sorted(self.library.cells.keys())
        if not names:
            self.on_mode_status("no cells to reference yet")
            return
        cell_name = _choose_from_list(self, "Add Cell Instance", "Cell to place:", names)
        if not cell_name:
            return
        # Placed unrotated -- no rotation prompt. Rotate afterwards with
        # the Rotate command / R key, or Edit Selected... for an exact
        # angle/magnification/mirror.
        if self.on_commit:
            self.on_commit("sref", self.current_layer, [pt],
                            {"cell_name": cell_name, "rotation": 0.0,
                             "magnification": 1.0, "x_reflection": False})

    def _prompt_aref(self):
        """Create > Array Instance: click the placement point, choose the
        cell to repeat (same picker as Cell Instance), then fill in the
        array's columns/rows/spacing/rotation/mirror in one dialog (see
        _prompt_aref_params). Mirrors _prompt_sref, but places an ARef
        (see hlayout.core.shapes.ARef) instead of a plain SRef -- use
        SMASH (Edit > Smash Selected to SRefs, or the SMASH command) to
        explode the placed array back into individual cell instances."""
        pt = self._pending_points[0]
        self._pending_points = []
        if self.on_list_cells is not None:
            names = sorted(set(self.on_list_cells()))
        else:
            names = sorted(self.library.cells.keys())
        if not names:
            self.on_mode_status("no cells to reference yet")
            return
        cell_name = _choose_from_list(self, "Add Array Instance", "Cell to place:", names)
        if not cell_name:
            return
        params = _prompt_aref_params(self)
        if params is None:
            return
        if self.on_commit:
            self.on_commit("aref", self.current_layer, [pt],
                            {"cell_name": cell_name, **params})

    # --- drawing --------------------------------------------------------
    def redraw(self):
        self.delete("all")
        self._item_to_shape = {}
        # Whether the per-instance ref-des annotation (SRef.label float)
        # should be drawn this pass -- it's tied to the technology's
        # ref-des annotation layer's visibility (see
        # _refdes_annotation_layer_visible). Computed once per redraw.
        self._refdes_anno_visible = self._refdes_annotation_layer_visible()
        # Cached once per redraw (not per shape) -- see _draw_shape's use
        # of it below. -1 (no layer configured) never matches a real
        # shape.layer, so the special-casing below is simply skipped.
        self._dielectric_layer_num = dielectric_layer_number(self.library)
        self._wire_layers = self._wire_bond_layers()
        if self.show_grid:
            self._draw_grid()
        if self.cell_name and self.cell_name in self.library.cells:
            self._draw_cell(self.cell_name, ox=0, oy=0, rot=0, mag=1, mirror=False, depth=0)
        self._draw_selection_highlight()
        self._draw_net_highlight()
        self._draw_sli()
        self._draw_reroute_target()
        self._draw_issue_markers()
        self._draw_short_highlight()
        self._draw_ref_marks()
        if (self.draw_mode == "iroute" or self._resume_iroute) and self.iroute_tool is not None:
            self.iroute_tool.draw()             # its preview stays up while zooming / panning

    # --- Straight-line interconnects (Auto Place) ----------------------------
    #: net class -> SLI colour (signal yellow: white read as a wire bond on
    #: the light bond layer); a connection longer than SLI_LONG_UM is red
    SLI_COLORS = {"signal": "#ffe14d", "power": "#76ff03", "ground": "#64b5f6"}
    SLI_LONG_COLOR = "#ff3b30"
    #: line width (px) for power / ground and long SLIs; signal SLIs are 1 px
    SLI_THICK_PX = 3
    SLI_LONG_UM = 15000
    #: View > Straight-Line Interconnects; App sets sli_provider (a callable
    #: returning Session.sli()'s dict) and the tick-box state below
    show_sli = False
    sli_provider = None
    sli_show_power = True
    sli_last = None
    #: what the last SLI was worked out from (see _sli_signature) and how
    #: long it took; above SLI_LIVE_DRAG_S it isn't redone during a drag
    _sli_sig = None
    _sli_cost = 0.0
    SLI_LIVE_DRAG_S = 0.15
    #: View > Unrouted Nets: the one net picked from the list -- drawn
    #: thick in SLI_FOCUS_COLOR with a ring round each loose end so even a
    #: short gap shows; sli_focus_only hides every other net's lines
    sli_focus = None
    sli_focus_only = False
    #: Count SLIs: one SLI of the focus net, (x0, y0, x1, y1) -- only that
    #: one is picked out; the net's other gaps draw as usual
    sli_focus_seg = None
    SLI_FOCUS_COLOR = "#ff00ff"
    SLI_FOCUS_RING_PX = 9
    #: smallest area (um) Focus zooms to, so a short gap has context round it
    SLI_FOCUS_MIN_UM = 3000

    def _sli_signature(self):
        """A cheap fingerprint of everything the SLIs depend on: the shown
        cell's shapes and placed parts, the cells those parts use, and the
        design's net names. Same fingerprint, same SLIs."""
        lib = self.library
        cell = lib.cells.get(self.cell_name)
        if cell is None:
            return None
        h = 0
        for sh in cell.shapes:
            pts = getattr(sh, "points", None)
            h = hash((h, sh.layer, tuple(pts) if pts is not None else id(sh),
                      getattr(sh, "pin", ""), getattr(sh, "width", 0)))
        used = set()
        for r in cell.srefs:
            h = hash((h, r.cell_name, tuple(r.origin), r.rotation, r.x_reflection, r.label))
            used.add(r.cell_name)
        for name in sorted(used):
            c = lib.cells.get(name)
            if c is not None:
                h = hash((h, name, len(c.shapes), len(c.srefs),
                          sum(len(getattr(s, "points", ()) or ()) for s in c.shapes)))
        return (self.cell_name, id(cell), len(cell.shapes), len(cell.srefs), h,
                lib.tech_params.get("net_names"), lib.tech_params.get("route_rules"))

    def recalc_sli(self):
        """Throw the cached straight-line interconnects away and work them
        out again from the design as it is now (SLI RECALC, View >
        Recalculate SLI, F5) -- for a change the quick fingerprint can't
        see, e.g. a pad moved inside a placed substrate cell."""
        self.sli_last = None
        self._sli_sig = None
        self.redraw()

    @staticmethod
    def sli_class(net):
        n = (net or "").upper()
        if n in ("GND", "AGND", "DGND", "VSS", "0V") or n.endswith("GND"):
            return "ground"
        if n.startswith(("VCC", "VDD", "VEE", "+", "V+", "V-")):
            return "power"
        return "signal"

    def _draw_sli(self):
        """Every named net as straight lines along its minimum spanning
        tree, pad to pad -- redrawn with the layout, so they follow a part
        while it is dragged. Nothing is added to the design."""
        if not self.show_sli or self.sli_provider is None:
            return
        # Working the SLIs out can be slow on a routed board (it traces the
        # copper): only redo it when the design has actually changed, and
        # -- if it IS slow -- not on every frame of a drag; the drag shows
        # the last lines and they're redone once on release.
        sig = self._sli_signature()
        dragging = self._drag_start_mouse is not None or self._group_drag or self._carry is not None
        if self.sli_last is not None and (
                sig == self._sli_sig or (dragging and self._sli_cost > self.SLI_LIVE_DRAG_S)):
            data = self.sli_last
        else:
            import time as _time
            t0 = _time.perf_counter()
            try:
                data = self.sli_provider()
            except Exception:
                return
            self._sli_cost = _time.perf_counter() - t0
            self._sli_sig = sig
        self.sli_last = data
        tag = "sli"
        focus = self.sli_focus
        for n in data.get("nets", []):
            if focus is not None and n["net"] == focus:
                continue                       # drawn last, on top
            if focus is not None and self.sli_focus_only:
                continue
            cls = self.sli_class(n["net"])
            if cls != "signal" and not self.sli_show_power:
                continue
            col = self.SLI_COLORS.get(cls, "#ffe14d")
            wpx = self._wire_px()
            for (x0, y0, x1, y1) in n["segments"]:
                long_ = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 > self.SLI_LONG_UM
                p0, p1 = self.to_px(x0, y0), self.to_px(x1, y1)
                self.create_line(p0[0], p0[1], p1[0], p1[1], fill=self.SLI_LONG_COLOR if long_ else col,
                                 width=max(wpx, self.SLI_THICK_PX) if (long_ or cls != "signal")
                                 else wpx,
                                 dash=(4, 3) if long_ else None, tags=tag)
        if focus is not None:
            fc, r = self.SLI_FOCUS_COLOR, self.SLI_FOCUS_RING_PX
            seg = self.sli_focus_seg
            for n in data.get("nets", []):
                if n["net"] != focus:
                    continue
                # a stale one-SLI pick (not on this net any more) picks out the whole net
                if seg is not None and not any(self._same_sli(seg, s) for s in n["segments"]):
                    seg = None
                for (x0, y0, x1, y1) in n["segments"]:
                    p0, p1 = self.to_px(x0, y0), self.to_px(x1, y1)
                    if seg is not None and not self._same_sli(seg, (x0, y0, x1, y1)):
                        if not self.sli_focus_only:
                            col = self.SLI_COLORS.get(self.sli_class(focus), "#ffe14d")
                            self.create_line(p0[0], p0[1], p1[0], p1[1], fill=col,
                                             width=self._wire_px(), tags=tag)
                        continue
                    self.create_line(p0[0], p0[1], p1[0], p1[1], fill=fc, width=3, tags=tag)
                    for px, py in (p0, p1):
                        self.create_oval(px - r, py - r, px + r, py + r, outline=fc, width=2,
                                         tags=tag)

    @staticmethod
    def _same_sli(a, b, tol=2.0):
        """Two SLIs (x0, y0, x1, y1) with the same ends, either way round."""
        f = max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]), abs(a[3] - b[3]))
        r = max(abs(a[0] - b[2]), abs(a[1] - b[3]), abs(a[2] - b[0]), abs(a[3] - b[1]))
        return min(f, r) <= tol

    # --- schematic cross-probing (gui/schematic_window.py) ------------------
    #: {ref-des label: colour} -- parts outlined on the canvas (the parts
    #: placed from the Schematic Placement window)
    ref_marks: dict = {}
    #: Zoom Window round a part picked from the schematic: at least this
    #: much across, so its neighbours show
    REF_FOCUS_MIN_UM = 6000

    def ref_box(self, label):
        """World box of the instance labelled ``label`` in the current
        cell, or None."""
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return None
        r = next((r for r in cell.srefs if r.label == label), None)
        if r is None:
            return None
        b = self.library.cell_bbox(r.cell_name)
        if not b:
            return None
        th = math.radians(float(r.rotation))
        c, sn = math.cos(th), math.sin(th)
        m = r.magnification or 1.0
        xs, ys = [], []
        for x, y in ((b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])):
            if r.x_reflection:
                y = -y
            x, y = x * m, y * m
            xs.append(x * c - y * sn + r.origin[0])
            ys.append(x * sn + y * c + r.origin[1])
        return (min(xs), min(ys), max(xs), max(ys))

    def focus_ref(self, label, zoom=True):
        """Select the instance labelled ``label`` and, with ``zoom``, Zoom
        Window round it. Returns the sref or None."""
        cell = self.library.cells.get(self.cell_name)
        r = next((r for r in cell.srefs if r.label == label), None) if cell else None
        if r is None:
            return None
        self.selected = ("sref", r)
        self.selected_multi = []
        b = self.ref_box(label)
        if zoom and b:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            hw = max((b[2] - b[0]) / 2.0, self.REF_FOCUS_MIN_UM / 2.0)
            hh = max((b[3] - b[1]) / 2.0, self.REF_FOCUS_MIN_UM / 2.0)
            self.zoom_to_window(cx - hw, cy - hh, cx + hw, cy + hh, padding=0.1)
        else:
            self.redraw()
        return r

    def _draw_ref_marks(self):
        if not self.ref_marks:
            return
        for label, col in self.ref_marks.items():
            b = self.ref_box(label)
            if not b:
                continue
            x0, y0 = self.to_px(b[0], b[1])
            x1, y1 = self.to_px(b[2], b[3])
            self.create_rectangle(min(x0, x1) - 3, min(y0, y1) - 3, max(x0, x1) + 3,
                                  max(y0, y1) + 3, outline=col, width=2, dash=(6, 3),
                                  tags="ref_mark")

    def focus_sli(self, net, seg, zoom=True):
        """Pick out one SLI -- ``seg`` (x0, y0, x1, y1) of ``net`` -- drawn
        thick with its two ends ringed, and with ``zoom`` Zoom Window round
        it (at least SLI_FOCUS_MIN_UM across, so a short one has context).
        ``net`` None clears it. Turns the SLI on."""
        self.sli_focus = net
        self.sli_focus_seg = None if net is None else tuple(float(v) for v in seg)
        if net is None:
            self.redraw()
            return
        self.show_sli = True
        if zoom:
            x0, y0, x1, y1 = self.sli_focus_seg
            m = self.SLI_FOCUS_MIN_UM
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            hw = max(abs(x1 - x0) / 2.0, m / 2.0)
            hh = max(abs(y1 - y0) / 2.0, m / 2.0)
            self.zoom_to_window(cx - hw, cy - hh, cx + hw, cy + hh, padding=0.25)
        else:
            self.redraw()

    def sli_unrouted(self):
        """The SLI data as it stands (worked out now if it isn't cached)."""
        if self.sli_provider is None:
            return {"nets": [], "total": 0.0}
        if self.sli_last is None or self._sli_signature() != self._sli_sig:
            self.sli_last = self.sli_provider()
            self._sli_sig = self._sli_signature()
        return self.sli_last

    def focus_sli_net(self, net, zoom=True):
        """Pick ``net`` out of the SLIs (None clears it) and, with
        ``zoom``, Zoom Window round its unrouted connections. Turns the
        SLI on. Returns that net's SLI entry, or None."""
        self.sli_focus = net
        self.sli_focus_seg = None
        if net is None:
            self.redraw()
            return None
        self.show_sli = True
        entry = next((n for n in self.sli_unrouted().get("nets", []) if n["net"] == net), None)
        if entry is None or not entry["segments"]:
            self.redraw()
            return entry
        if zoom:
            xs = [v for s in entry["segments"] for v in (s[0], s[2])]
            ys = [v for s in entry["segments"] for v in (s[1], s[3])]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            m = self.SLI_FOCUS_MIN_UM
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            hw, hh = max((x1 - x0) / 2.0, m / 2.0), max((y1 - y0) / 2.0, m / 2.0)
            self.zoom_to_window(cx - hw, cy - hh, cx + hw, cy + hh, padding=0.25)
        else:
            self.redraw()
        return entry

    # --- Highlight Net overlay ----------------------------------------------
    #: outline colour of a highlighted net's copper / pad boxes
    NET_HIGHLIGHT_COLOR = "#00ff66"
    NET_HIGHLIGHT_PAD_COLOR = "#ffffff"

    def _draw_net_highlight(self):
        """Draw Session.highlight_net()'s result (set as
        self.net_highlight by App.refresh_all): every piece of the net's
        copper outlined thick, stippled over, and every pad on it boxed --
        on top of the layout, only while the traced cell is shown."""
        tr = getattr(self, "net_highlight", None)
        if tr is None or getattr(tr, "cell_name", self.cell_name) != self.cell_name:
            return
        tr = self._follow_net_highlight(tr)
        tag = "net_highlight"
        col = self.NET_HIGHLIGHT_COLOR
        for _layer, poly in tr.pieces:
            rings = [poly.exterior] + list(poly.interiors)
            for k, ring in enumerate(rings):
                pts = []
                for x, y in ring.coords:
                    pts.extend(self.to_px(x, y))
                if len(pts) < 6:
                    continue
                if k == 0:
                    self.create_polygon(*pts, fill=col, stipple="gray25", outline="",
                                        tags=tag)
                self.create_line(*pts, fill=col, width=3, tags=tag)
        for (x0, y0, x1, y1) in getattr(tr, "pad_boxes", []):
            p0, p1 = self.to_px(x0, y0), self.to_px(x1, y1)
            self.create_rectangle(min(p0[0], p1[0]) - 3, min(p0[1], p1[1]) - 3,
                                  max(p0[0], p1[0]) + 3, max(p0[1], p1[1]) + 3,
                                  outline=self.NET_HIGHLIGHT_PAD_COLOR, width=2, tags=tag)

    #: set by the App: a callable returning the highlight traced again
    retrace_net_highlight = None

    # --- Highlight Shorts overlay -------------------------------------------
    #: Session.shorts_overlay()'s result, set by the App after every change
    #: (None / [] = nothing to show)
    short_highlight = None
    #: the spot (index into shorts_window.short_points()) Go to Next Short,
    #: Edit > Shorts... or SHORTS NEXT last went to
    short_cursor = -1
    SHORT_HIGHLIGHT_COLOR = "#ff2020"
    SHORT_MARK_COLOR = "#ffff00"

    def _draw_short_highlight(self):
        """Every short circuit: all the copper of the shorted nets filled
        red and outlined thick, and each place where the nets meet ringed
        with a red/yellow target and labelled with the nets -- drawn on
        top of the layout so a short can't be missed."""
        shorts = getattr(self, "short_highlight", None)
        if not shorts:
            return
        tag = "short_highlight"
        col, mark = self.SHORT_HIGHLIGHT_COLOR, self.SHORT_MARK_COLOR
        for sh in shorts:
            if sh.get("cell_name", self.cell_name) != self.cell_name:
                continue
            for _layer, poly in sh.get("pieces") or []:
                for k, ring in enumerate([poly.exterior] + list(poly.interiors)):
                    pts = []
                    for x, y in ring.coords:
                        pts.extend(self.to_px(x, y))
                    if len(pts) < 6:
                        continue
                    if k == 0:
                        self.create_polygon(*pts, fill=col, stipple="gray50", outline="",
                                            tags=tag)
                    self.create_line(*pts, fill=col, width=3, tags=tag)
            label = " + ".join(sh.get("nets") or [])
            for i, (x, y) in enumerate(sh.get("at") or []):
                px, py = self.to_px(x, y)
                for r, c in ((18, mark), (12, col), (6, mark)):
                    self.create_oval(px - r, py - r, px + r, py + r, outline=c, width=3,
                                     tags=tag)
                self.create_line(px - 24, py, px + 24, py, fill=mark, width=2, tags=tag)
                self.create_line(px, py - 24, px, py + 24, fill=mark, width=2, tags=tag)
                if i == 0 and label:
                    self.create_text(px + 22, py - 22, text="SHORT: " + label, anchor="sw",
                                     fill=mark, font=("Segoe UI", 10, "bold"), tags=tag)

    def _layout_signature(self):
        """Cheap fingerprint of the shown cell's geometry: where every
        instance is and every shape's extent -- changes when a part or a
        track moves, is added or is deleted."""
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            return None
        return (tuple((r.cell_name, tuple(r.origin), r.rotation, r.x_reflection)
                      for r in cell.srefs),
                tuple((sh.layer, tuple(sh.bbox())) for sh in cell.shapes))

    def _follow_net_highlight(self, tr):
        """The highlight follows the design: once a drag has ended, a
        changed layout has the net traced again (a moved part's pads and
        copper show where they now are)."""
        if self.retrace_net_highlight is None or getattr(self, "_drag_start_mouse", None) \
                is not None or getattr(self, "_group_drag", False):
            return tr
        sig = self._layout_signature()
        if getattr(tr, "_sig", None) is None:
            tr._sig = sig
            return tr
        if tr._sig == sig:
            return tr
        new = self.retrace_net_highlight() or tr
        new._sig = sig
        self.net_highlight = new
        return new

    def start_highlight_net(self):
        """Edit > Highlight Net: each click traces the net under the
        cursor via on_commit("hilite", ...). Stays armed; Esc exits (the
        highlight stays until Edit > Clear Net Highlight)."""
        self.set_mode("hilite")

    # --- issue markers (Extract Netlist, ...) -----------------------------
    #: marker kind -> outline colour
    ISSUE_MARKER_COLORS = {
        "open": "#ff3b30",        # open bond end
        "unresolved": "#ffcc00",  # pin with no RefDes / no pin number
        "unassigned": "#ff3b30",  # pin on an unticked layer
        "floating": "#ff9500",    # net with no pins
        "pin": "#00d0ff",         # an ordinary member of the selected net
    }

    def set_issue_markers(self, markers, cell_name=None):
        """Show markers on the canvas. `markers` is a list of dicts with
        "x", "y" (DBU, in `cell_name`'s coordinates), "kind" (a key of
        ISSUE_MARKER_COLORS), optional "label" and "active" (bool -- the
        one the user picked, drawn larger with its label), optional
        "color" (overrides the kind's colour) and "points" (an outline to
        draw too, e.g. a DRC violation's polygon). Markers only draw
        while the canvas shows `cell_name` (default: current)."""
        self.issue_markers = list(markers)
        self.issue_marker_cell = cell_name or self.cell_name
        self.delete("issue_marker")
        self._draw_issue_markers()

    def clear_issue_markers(self):
        self.issue_markers = []
        self.issue_marker_cell = None
        self.delete("issue_marker")

    def _draw_issue_markers(self):
        if not self.issue_markers or self.issue_marker_cell != self.cell_name:
            return
        tag = "issue_marker"
        actives = []

        def colour(m):
            return m.get("color") or self.ISSUE_MARKER_COLORS.get(m.get("kind"), "#ff3b30")

        def outline(m, width):
            pts = m.get("points") or []
            if len(pts) < 2:
                return
            flat = []
            for x, y in list(pts) + [pts[0]]:
                flat.extend(self.to_px(x, y))
            self.create_line(*flat, fill=colour(m), width=width, tags=tag)
        for m in self.issue_markers:
            if m.get("active"):
                actives.append(m)
                continue
            px, py = self.to_px(m["x"], m["y"])
            col = colour(m)
            outline(m, 2)
            r = 6
            self.create_oval(px - r, py - r, px + r, py + r, outline=col, width=2, tags=tag)
        for m in actives:   # drawn last so they sit on top
            px, py = self.to_px(m["x"], m["y"])
            col = colour(m)
            outline(m, 3)
            r, arm = 12, 22
            self.create_oval(px - r, py - r, px + r, py + r, outline=col, width=3, tags=tag)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                self.create_line(px + dx * (r - 4), py + dy * (r - 4),
                                 px + dx * arm, py + dy * arm,
                                 fill=col, width=2, tags=tag)
            label = m.get("label")
            if label:
                tid = self.create_text(px + arm + 4, py - arm, text=label, anchor="w",
                                       fill="white", font=("TkDefaultFont", 9), tags=tag)
                bb = self.bbox(tid)
                if bb:
                    self.create_rectangle(bb[0] - 3, bb[1] - 1, bb[2] + 3, bb[3] + 1,
                                          fill="#0d1117", outline=col, tags=tag)
                    self.tag_raise(tid)
        self.tag_raise(tag)

    def _draw_grid(self):
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1 or h <= 1:
            return
        minor_px = self.grid_dbu * self.scale
        if minor_px < 3:
            return  # too dense; skip to avoid melting the canvas
        x0, y0 = self.to_dbu(0, 0)
        x1, y1 = self.to_dbu(w, h)

        # Pad the drawn area beyond the viewport so a short pan
        # (translated in place via move(), see _pan_move_evt) doesn't
        # reveal a blank gap at the edge before the next full redraw
        # regenerates the grid around the new position.
        pad_x = (x1 - x0) * 0.25
        pad_y = (y0 - y1) * 0.25
        gx0 = int((x0 - pad_x) // self.grid_dbu) - 1
        gx1 = int((x1 + pad_x) // self.grid_dbu) + 1
        gy0 = int((y1 - pad_y) // self.grid_dbu) - 1
        gy1 = int((y0 + pad_y) // self.grid_dbu) + 1

        # Every minor-grid intersection in the (padded) viewport gets a
        # dot -- no thinning/skipping. At zoom levels far enough out,
        # that can be tens of thousands of points (bounded by the
        # minor_px < 3 cutoff above, so at most roughly one dot per
        # 3x3 screen pixels), which is far too many individual
        # create_oval() canvas items to create every redraw without
        # stalling the UI. So the whole grid is rasterized into a
        # single PhotoImage instead -- one canvas item, however many
        # dots it contains. See _draw_grid_raster().
        self._draw_grid_raster(w, h, gx0, gx1, gy0, gy1)

    def _draw_grid_raster(self, w, h, gx0, gx1, gy0, gy1):
        """Render every grid dot in [gx0, gx1] x [gy0, gy1] (grid-index
        space) into one PhotoImage covering the viewport, then place it
        as a single create_image() canvas item. Uses numpy when it's
        installed, to fill the whole dot set with a few vectorized
        array ops (effectively O(1) canvas/Tcl calls regardless of dot
        count); falls back to a pure-Tk PhotoImage.put() path -- still
        one canvas item, just built with a Python loop -- when numpy
        isn't available, matching the lazy numpy import used by the
        Trim Simulator elsewhere in this GUI (see requirements.txt)."""
        bg = self.cget("bg") or "#1e1e1e"
        minor_color = "#3a3a3a"
        major_color = "#666666"

        try:
            import numpy as np
        except ImportError:
            np = None

        if np is not None:
            img = self._raster_grid_numpy(np, w, h, gx0, gx1, gy0, gy1,
                                           bg, minor_color, major_color)
        else:
            img = self._raster_grid_pure(w, h, gx0, gx1, gy0, gy1,
                                          bg, minor_color, major_color)
        if img is None:
            return
        # Keep a reference -- Tk drops/blank the image if the Python
        # PhotoImage object is garbage-collected, even while it's still
        # showing on the canvas.
        self._grid_image = img
        self.create_image(0, 0, anchor="nw", image=img, tags=("grid",))

    def _raster_grid_numpy(self, np, w, h, gx0, gx1, gy0, gy1,
                            bg, minor_color, major_color):
        bg_rgb = self._hex_to_rgb(bg)
        minor_rgb = self._hex_to_rgb(minor_color)
        major_rgb = self._hex_to_rgb(major_color)

        arr = np.empty((h, w, 3), dtype=np.uint8)
        arr[:, :] = bg_rgb

        cols = np.arange(gx0, gx1 + 1)
        rows = np.arange(gy0, gy1 + 1)
        px = np.round(cols * self.grid_dbu * self.scale + self.offset_x).astype(np.int64)
        py = np.round(-rows * self.grid_dbu * self.scale + self.offset_y).astype(np.int64)

        col_ok = (px >= 0) & (px < w)
        row_ok = (py >= 0) & (py < h)
        px, cols = px[col_ok], cols[col_ok]
        py, rows = py[row_ok], rows[row_ok]
        if px.size == 0 or py.size == 0:
            return self._to_photoimage(arr)

        # A dot is "major" only at a true major-grid intersection --
        # column AND row both on a major line -- not just whichever
        # column it's in. Conditioning on the column alone (as an
        # earlier version of this did) made every dot the whole way
        # down a major column render big, so the vertical axis showed
        # nothing but major-looking dots.
        col_major = (cols % self.GRID_MAJOR_EVERY) == 0
        row_major = (rows % self.GRID_MAJOR_EVERY) == 0
        Y, X = np.meshgrid(py, px, indexing="ij")  # both shape (rows, cols)
        is_major = row_major[:, None] & col_major[None, :]

        # Stamp each dot as a (2r+1) x (2r+1) square blob around its
        # exact pixel, minor dots first, then major dots on top (so a
        # major dot's larger blob always wins where the two overlap).
        min_y, min_x = Y[~is_major], X[~is_major]
        r = self.GRID_MINOR_DOT_R
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                yy = np.clip(min_y + dy, 0, h - 1)
                xx = np.clip(min_x + dx, 0, w - 1)
                arr[yy, xx] = minor_rgb

        maj_y, maj_x = Y[is_major], X[is_major]
        r = self.GRID_MAJOR_DOT_R
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                yy = np.clip(maj_y + dy, 0, h - 1)
                xx = np.clip(maj_x + dx, 0, w - 1)
                arr[yy, xx] = major_rgb

        return self._to_photoimage(arr)

    def _raster_grid_pure(self, w, h, gx0, gx1, gy0, gy1,
                           bg, minor_color, major_color):
        # master=self pins the image to THIS widget's Tk interpreter --
        # without it a PhotoImage binds to tk._default_root, which throws
        # `image "pyimageN" doesn't exist` on create_image() if anything
        # ever created a second Tk root (e.g. a mis-set-up test harness).
        img = tk.PhotoImage(master=self, width=w, height=h)
        img.put(bg, to=(0, 0, w, h))
        for i in range(gx0, gx1 + 1):
            px, _ = self.to_px(i * self.grid_dbu, 0)
            px = int(round(px))
            if px < 0 or px >= w:
                continue
            col_major = (i % self.GRID_MAJOR_EVERY) == 0
            for j in range(gy0, gy1 + 1):
                _, py = self.to_px(0, j * self.grid_dbu)
                py = int(round(py))
                if py < 0 or py >= h:
                    continue
                # Major only at a true intersection -- both the column
                # and the row on a major line -- see the numpy path's
                # comment above for why the row also has to match.
                major = col_major and (j % self.GRID_MAJOR_EVERY) == 0
                color = major_color if major else minor_color
                r = self.GRID_MAJOR_DOT_R if major else self.GRID_MINOR_DOT_R
                img.put(color, to=(px - r, py - r, px + r + 1, py + r + 1))
        return img

    @staticmethod
    def _hex_to_rgb(hex_color):
        hex_color = hex_color.lstrip("#")
        return tuple(int(hex_color[i:i + 2], 16) for i in (0, 2, 4))

    def _to_photoimage(self, arr):
        h, w = arr.shape[:2]
        header = ("P6 %d %d 255 " % (w, h)).encode("ascii")
        # master=self -- see _raster_grid_pure() for why this matters.
        return tk.PhotoImage(master=self, width=w, height=h,
                             data=header + arr.tobytes(), format="PPM")

    def _draw_cell(self, name, ox, oy, rot, mag, mirror, depth):
        if depth > 64:
            return  # guard against runaway/cyclic hierarchies
        cell = self.library.cells[name]

        # The shape or cell instance currently selected (kind "shape",
        # "vertex", or "edge" all point at a single Polygon/Path/
        # Rectangle/Text object; "sref" points at an SRef) is redrawn in
        # SELECTED_COLOR instead of its layer's colour, so it's visually
        # unambiguous what MOVE/ROTATE (and dragging) would act on.
        selected_shape = None
        selected_ref = None
        selected_aref = None
        if self.selected:
            kind = self.selected[0]
            if kind in ("shape", "vertex", "edge"):
                selected_shape = self.selected[1]
            elif kind == "sref":
                selected_ref = self.selected[1]
            elif kind == "aref":
                selected_aref = self.selected[1]
        multi_shape_ids = {id(s) for k, s in self.selected_multi if k == "shape"}
        multi_ref_ids = {id(s) for k, s in self.selected_multi if k == "sref"}
        multi_aref_ids = {id(s) for k, s in self.selected_multi if k == "aref"}

        # --- pass 1: every piece of REAL geometry in the cell -- its own
        # directly-drawn shapes, plus everything flattened through every
        # placed sref/aref -- collected and then drawn in one ascending-
        # layer order for the WHOLE cell. Within the same layer, entries
        # are ALSO ordered largest-area first (smallest-area last, i.e.
        # on top): a big same-layer fill/keep-out/board-outline shape
        # (e.g. a Substrate rectangle covering the whole board) is
        # visually and semantically background relative to the small
        # specific features sharing its layer (a pad, a trace, a
        # silkscreen mark) -- the small feature should stay visible and
        # clickable over the big one, regardless of which was placed
        # first. Ties (equal layer AND equal area) keep collection
        # order -- direct shapes first, then instances in cell.srefs/
        # arefs order -- same as the plain ascending-layer-only rule
        # this replaces for equal-area content. Without pooling across
        # instances at all, a large background/keep-out shape placed as
        # a LATER instance visually and click-wise buried EARLIER
        # instances' geometry purely because of insertion order,
        # regardless of layer or size -- exactly backwards from
        # "ascending layer order regardless of creation order", which
        # direct shapes alone already honoured.
        entries = []

        def add(layer_num, area, fn):
            entries.append((layer_num, area, fn))

        for shape in cell.shapes:
            is_selected = (shape is selected_shape) or (id(shape) in multi_shape_ids)

            def draw_direct(shape=shape, is_selected=is_selected):
                layer = self.library.layers[shape.layer]
                if not layer.visible:
                    return
                item = self._draw_shape(shape, layer, selected=is_selected)
                if item is not None:
                    self._item_to_shape[item] = ("shape", shape)
                if (self.show_pin_numbers and isinstance(shape, (Polygon, Rectangle))
                        and getattr(shape, "pin", "")):
                    self._draw_pin_label(shape)

            add(shape.layer, self._shape_area(shape), draw_direct)

        for ref in cell.srefs:
            highlight = (ref is selected_ref) or (id(ref) in multi_ref_ids)
            self._collect_sref(ref, depth, add, highlight=highlight)

        for aref in cell.arefs:
            highlight = (aref is selected_aref) or (id(aref) in multi_aref_ids)
            for origin in aref.instance_origins():
                instance = SRef(cell_name=aref.cell_name, origin=origin, rotation=aref.rotation,
                                 magnification=aref.magnification, x_reflection=aref.x_reflection)
                self._collect_sref(instance, depth, add, highlight=highlight,
                                   click_target=("aref", aref))

        entries.sort(key=lambda e: (e[0], -e[1]))   # stable: exact ties keep collection order
        for _layer_num, _area, fn in entries:
            fn()

        # --- pass 2: chrome -- hit-regions, selection handles, ref-des
        # labels -- always drawn LAST so none of it is ever buried under
        # any real geometry, from any instance, however the cells were
        # ordered.

        # 2a: an invisible hit-region covering each sref's WHOLE bounding
        # box, so a part whose footprint is mostly unfilled outline with
        # only small pads (an SMD cap: two pads + a hollow body) is still
        # clickable in its empty middle. All created here, before the
        # handles/labels, and each pushed under every real shape so a
        # hit-region can never outrank actual geometry. Ordered SMALLEST
        # bbox first: successive tag_lower() calls leave the smallest
        # instance's hit-region highest among the hit-regions, so a click
        # where a small part (a resistor) sits inside a big container or
        # board instance's bounding box selects the small part, not the
        # container.
        from ..core.library import _transform_bbox
        _hit_specs = []
        for ref in cell.srefs:
            box = self._cell_bbox_safe(ref.cell_name)
            if box is None:
                continue
            x1, y1, x2, y2 = _transform_bbox(box, ref)
            _hit_specs.append((abs((x2 - x1) * (y2 - y1)), ref, (x1, y1, x2, y2)))
        _hit_specs.sort(key=lambda s: s[0])
        for _area, ref, (x1, y1, x2, y2) in _hit_specs:
            p0 = self.to_px(x1, y1)
            p1 = self.to_px(x2, y2)
            hit = self.create_rectangle(*p0, *p1, outline="", fill="")
            self.tag_lower(hit)
            self._item_to_shape[hit] = ("sref", ref)

        for ref in cell.srefs:
            highlight = (ref is selected_ref) or (id(ref) in multi_ref_ids)
            # A small selectable handle at the instance origin, since the
            # instance itself has no single canvas item of its own.
            hx, hy = self.to_px(*ref.origin)
            handle_color = self.SELECTED_COLOR if highlight else "#ff66ff"
            handle = self.create_rectangle(hx - 4, hy - 4, hx + 4, hy + 4,
                                            outline=handle_color, fill="",
                                            width=2 if highlight else 1)
            self._item_to_shape[handle] = ("sref", ref)
            if ref.label and getattr(self, "_refdes_anno_visible", True):
                baked = self._refdes_baked_shape(ref)
                if baked is None:
                    # Per-instance floating ref-des (SRef.label) -- drawn
                    # every redraw at the instance's bbox CENTRE plus
                    # ref.label_offset, so it tracks the part and can be
                    # dragged clear of it without moving the part
                    # (kind "sref_label"). Fixed on-screen px size
                    # (ref.label_height, not zoom-scaled) with a backing
                    # rectangle, same as the Measure tool's label.
                    ax, ay = self._sref_label_anchor(ref)
                    lx, ly = self.to_px(ax, ay)
                    label_color = self.SELECTED_COLOR if highlight else "#ffdd55"
                    label_item = self.create_text(lx, ly, text=ref.label, fill=label_color,
                                                   font=self._get_font(ref.label_height),
                                                   anchor="center")
                    bbox = self.bbox(label_item)
                    if bbox:
                        x0b, y0b, x1b, y1b = bbox
                        backing = self.create_rectangle(x0b - 2, y0b - 1, x1b + 2, y1b + 1,
                                                         fill="#0d1117", outline=label_color)
                        self.tag_raise(label_item)
                        self._item_to_shape[backing] = ("sref_label", ref)
                    self._item_to_shape[label_item] = ("sref_label", ref)
                else:
                    # The ref-des is a real Text shape baked on its
                    # assigned layer inside the instance's own cell
                    # (Session.generate_resistor()). Draw a drag handle
                    # over it (kind "sref_reftext") so it can be
                    # repositioned for this one instance without entering
                    # the cell -- dragging translates the Text's origin
                    # in that cell.
                    tf = self._sref_transform(ref)
                    tx0, ty0, tx1, ty1 = baked.bbox()
                    corners = [tf((tx0, ty0)), tf((tx1, ty0)), tf((tx1, ty1)), tf((tx0, ty1))]
                    xs = [self.to_px(*c)[0] for c in corners]
                    ys = [self.to_px(*c)[1] for c in corners]
                    hx0, hy0, hx1, hy1 = min(xs), min(ys), max(xs), max(ys)
                    hcol = self.SELECTED_COLOR if highlight else "#ffdd55"
                    hitem = self.create_rectangle(hx0 - 2, hy0 - 2, hx1 + 2, hy1 + 2,
                                                   outline=hcol, dash=(2, 2),
                                                   width=2 if highlight else 1)
                    self._item_to_shape[hitem] = ("sref_reftext", ref)
        for aref in cell.arefs:
            highlight = (aref is selected_aref) or (id(aref) in multi_aref_ids)
            # One selectable handle at the array's own origin (position
            # 0,0 of the grid) -- the whole ARef is one selection/move/
            # rotate/delete/smash unit, not per-instance.
            hx, hy = self.to_px(*aref.origin)
            handle_color = self.SELECTED_COLOR if highlight else "#ff66ff"
            handle = self.create_rectangle(hx - 5, hy - 5, hx + 5, hy + 5,
                                            outline=handle_color, fill="",
                                            width=2 if highlight else 1)
            self._item_to_shape[handle] = ("aref", aref)

    def _refdes_annotation_layer_visible(self) -> bool:
        """Whether the per-instance ref-des annotation (SRef.label,
        floated at the instance origin) should be drawn this pass.

        If the technology names a ref-des annotation layer, the
        annotation follows THAT layer's visibility, so every
        ref-designator hides together with the rest of the ref-des
        documentation. If none is named (-1, the default) the
        annotation is still shown -- EXCEPT when every layer is hidden
        ("All Off"), where the expectation is a blank canvas rather
        than these labels floating on nothing."""
        n = load_refdes_annotation_layer(self.library)
        if n is not None and n >= 0:
            try:
                return bool(self.library.layers[n].visible)
            except (KeyError, IndexError):
                pass
        return any(layer.visible for layer in self.library.layers)

    def _refdes_baked_shape(self, ref: SRef):
        """The real Text shape inside `ref`'s cell that carries this
        instance's exact label (its ref-des baked on the assigned layer,
        as Session.generate_resistor() does), or None. When it exists the
        per-instance floating annotation is suppressed -- the ref-des
        shows only on its assigned layer -- and the baked Text gets a
        drag handle instead (kind "sref_reftext"). A cell that only bakes
        a prefix *placeholder* ("C" for "C1") has no exact-match Text, so
        its floating "C1" still shows."""
        if not ref.label:
            return None
        child = self.library.cells.get(ref.cell_name)
        if child is None:
            return None
        for sh in child.shapes:
            if isinstance(sh, Text) and sh.text == ref.label:
                return sh
        return None

    def _refdes_baked_into_cell(self, ref: SRef) -> bool:
        return self._refdes_baked_shape(ref) is not None

    def _sref_label_anchor(self, ref: SRef):
        """Default DBU position of `ref`'s floated label: the centre of
        the instance's bounding box, shifted by ref.label_offset. Falls
        back to the instance origin if the cell's bbox can't be taken."""
        box = self._cell_bbox_safe(ref.cell_name)
        if box is not None:
            from ..core.library import _transform_bbox
            x1, y1, x2, y2 = _transform_bbox(box, ref)
            cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        else:
            cx, cy = ref.origin
        ox, oy = ref.label_offset
        return (cx + ox, cy + oy)

    @staticmethod
    def _shape_area(shape):
        """A shape's local bounding-box area, used only to break ties
        between two pieces of geometry sharing the same layer number --
        see _draw_cell. Never fails the draw itself: an unexpected shape
        without a usable bbox sorts as area 0 (smallest -- drawn last,
        i.e. on top), the safest default."""
        try:
            x1, y1, x2, y2 = shape.bbox()
            return abs(x2 - x1) * abs(y2 - y1)
        except Exception:
            return 0

    @staticmethod
    def _sref_transform(ref: SRef):
        """Return a function mapping a point in `ref`'s cell to the
        parent cell's coordinates (mirror, then scale, then rotate, then
        translate -- GDSII SREF order)."""
        return sref_transform(ref)

    @staticmethod
    def _parent_delta_to_local(ref: SRef, dx, dy):
        """Convert a translation in the parent cell to the equivalent
        translation inside `ref`'s cell (inverse of the SREF linear
        part: un-rotate, un-scale, un-mirror)."""
        theta = math.radians(ref.rotation)
        c, s = math.cos(theta), math.sin(theta)
        ux = (dx * c + dy * s) / ref.magnification
        uy = (-dx * s + dy * c) / ref.magnification
        if ref.x_reflection:
            uy = -uy
        return ux, uy

    def _collect_sref(self, ref: SRef, depth, add, highlight=False, click_target=None):
        """Collect (layer, draw_fn) entries for every real shape flattened
        through `ref`'s cell (recursively through any nested srefs)
        instead of drawing them immediately -- so the caller can pool
        them with entries from every other instance and the cell's own
        direct shapes, and draw the WHOLE cell in one globally
        layer-sorted pass (see _draw_cell). `click_target` is the
        ("sref"|"aref", obj) pair stored in _item_to_shape for every
        collected shape; defaults to this instance itself, but a caller
        flattening one array position of an ARef passes the ARef's own
        ("aref", aref) pair instead, so clicking any position's geometry
        selects the whole array, not a throwaway per-position SRef."""
        if depth > 64:
            return
        target = click_target if click_target is not None else ("sref", ref)
        transform = self._sref_transform(ref)
        if ref.cell_name not in self.library.cells:
            return
        child = self.library.cells[ref.cell_name]
        for shape in child.shapes:
            def draw_nested(shape=shape, transform=transform, target=target):
                layer = self.library.layers[shape.layer]
                if not layer.visible:
                    return
                item = self._draw_shape(shape, layer, transform=transform, selected=highlight)
                # Register every bit of the instance's own drawn geometry
                # (not just the small origin handle) as a click target for
                # the instance itself -- so clicking anywhere on a placed
                # part's visible body (e.g. a resistor's ink/pads) selects
                # and can drag the whole instance, the way clicking a
                # directly-drawn shape already does.
                if item is not None:
                    self._item_to_shape[item] = target
            add(shape.layer, self._shape_area(shape), draw_nested)
        for sub in child.srefs:
            # top_ref/click_target stays fixed at the OUTER placed
            # instance (or ARef) through the whole nested chain --
            # clicking anything inside a nested sub-instance still
            # selects/drags that outer instance, since the nested one
            # isn't independently placed in the current cell.
            self._collect_nested_sref(sub, transform, depth + 1, add, highlight=highlight,
                                       click_target=target)
        for sub_aref in child.arefs:
            # an ARef nested inside a placed cell -- expand each array
            # position to a throwaway SRef and recurse, same as
            # _draw_cell does for a top-level ARef.
            for origin in sub_aref.instance_origins():
                inst = SRef(cell_name=sub_aref.cell_name, origin=origin,
                            rotation=sub_aref.rotation,
                            magnification=sub_aref.magnification,
                            x_reflection=sub_aref.x_reflection)
                self._collect_nested_sref(inst, transform, depth + 1, add,
                                           highlight=highlight, click_target=target)

    def _collect_nested_sref(self, ref: SRef, parent_transform, depth, add, highlight=False,
                              click_target=None):
        if depth > 64:
            return
        theta = math.radians(ref.rotation)
        cos_t, sin_t = math.cos(theta), math.sin(theta)
        mag = ref.magnification
        ox, oy = ref.origin

        def transform(pt, ref=ref, cos_t=cos_t, sin_t=sin_t, mag=mag, ox=ox, oy=oy,
                       parent_transform=parent_transform):
            x, y = pt
            if ref.x_reflection:
                y = -y
            x *= mag
            y *= mag
            xr = x * cos_t - y * sin_t + ox
            yr = x * sin_t + y * cos_t + oy
            return parent_transform((xr, yr))

        if ref.cell_name not in self.library.cells:
            return
        target = click_target
        child = self.library.cells[ref.cell_name]
        for shape in child.shapes:
            def draw_nested(shape=shape, transform=transform, target=target):
                layer = self.library.layers[shape.layer]
                if not layer.visible:
                    return
                item = self._draw_shape(shape, layer, transform=transform, selected=highlight)
                if item is not None:
                    self._item_to_shape[item] = target
            add(shape.layer, self._shape_area(shape), draw_nested)
        for sub in child.srefs:
            self._collect_nested_sref(sub, transform, depth + 1, add, highlight=highlight,
                                       click_target=target)
        for sub_aref in child.arefs:
            for origin in sub_aref.instance_origins():
                inst = SRef(cell_name=sub_aref.cell_name, origin=origin,
                            rotation=sub_aref.rotation,
                            magnification=sub_aref.magnification,
                            x_reflection=sub_aref.x_reflection)
                self._collect_nested_sref(inst, transform, depth + 1, add,
                                           highlight=highlight, click_target=target)

    def _draw_shape(self, shape, layer, transform=None, selected=False):
        t = transform or (lambda p: p)
        # A selected shape is drawn in flat white (SELECTED_COLOR) instead
        # of its layer's own colour, so it's unambiguous which object
        # MOVE/ROTATE (or a mouse drag) would act on. For a Polygon/
        # Rectangle this is an outline box only -- never a solid white
        # fill, even on a filled/stippled layer, so a large selected shape
        # doesn't blot out everything underneath it.
        color = self.SELECTED_COLOR if selected else layer.color
        stipple = None if selected else _STIPPLE_BITMAPS.get(layer.stipple)
        if stipple and self.solid_fills:
            color = self._blend(color, stipple)     # a solid blend, no stipple
            stipple = None
        item = None

        if isinstance(shape, (Polygon, Rectangle)):
            coords = []
            for p in shape.points:
                px, py = self.to_px(*t(p))
                coords += [px, py]
            is_dielectric_input = (getattr(shape, "layer", None) == self._dielectric_layer_num
                                   and getattr(shape, "datatype", 0) == 0)
            if selected:
                item = self.create_polygon(coords, fill="", outline=color, width=2)
            elif layer.fill and not is_dielectric_input:
                item = self.create_polygon(coords, fill=color, outline=color,
                                            stipple=stipple if stipple else "", width=1)
            else:
                # No fill: outline only, no interior stipple/fill colour.
                item = self.create_polygon(coords, fill="", outline=color, width=2)
        elif isinstance(shape, Path):
            coords = []
            for p in shape.points:
                px, py = self.to_px(*t(p))
                coords += [px, py]
            width_px = max(1, shape.width * self.scale)
            wire = (shape.layer in getattr(self, "_wire_layers", ()) and len(shape.points) == 2)
            if wire:
                # a bond wire drawn at twice its diameter (display only --
                # the design keeps the real wire size), and never thinner
                # than 2 px, so it reads against the copper
                width_px = max(2, self.WIRE_DRAW_FACTOR * shape.width * self.scale)
            cap = tk.ROUND if shape.cap == PathCap.ROUND else (
                tk.PROJECTING if shape.cap == PathCap.SQUARE else tk.BUTT)
            # Stipple the stroke with the layer's fill pattern too, so a
            # thick conductor trace matches the crosshatch of the
            # Rectangles/Polygons on the same layer. Only when the line
            # is wide enough on screen for the pattern to read -- a
            # stippled 1-2 px line just turns dotty and can vanish (same
            # threshold the Path preview uses).
            line_stipple = stipple if (stipple and width_px >= 3 and not wire) else ""
            item = self.create_line(*coords, fill=color, width=width_px,
                                     capstyle=cap, joinstyle=tk.ROUND,
                                     stipple=line_stipple)
        elif isinstance(shape, Text):
            px, py = self.to_px(*t(shape.origin))
            size = max(6, int(shape.height * self.scale))
            fnt = self._get_font(size)
            # Tk's create_text angle= is measured counter-clockwise in
            # screen space; to_px() flips Y relative to DBU space, so a
            # positive shape.rotation (CCW in DBU/world space, matching the
            # convention used for SRef rotation) needs its sign flipped
            # here to still look CCW on screen.
            item = self.create_text(px, py, text=shape.text, fill=color,
                                     font=fnt, anchor="sw", angle=-shape.rotation)
        return item

    def _get_font(self, size):
        key = size
        if key not in self._font_cache:
            self._font_cache[key] = tkfont.Font(family="Courier", size=size)
        return self._font_cache[key]

    def _draw_pin_label(self, shape):
        """Stamp a Rectangle/Polygon's pin string at its centre, on a
        small dark chip so it reads over any layer colour -- the visual
        aid for the Number Pins tool. Skipped when the pad is smaller on
        screen than the label, so a tiny pad is never buried; the label
        and its chip both pick the same pad when clicked (so you can
        click the number itself to renumber it)."""
        xs = [p[0] for p in shape.points]
        ys = [p[1] for p in shape.points]
        x0, y0 = self.to_px(min(xs), min(ys))
        x1, y1 = self.to_px(max(xs), max(ys))
        w, h = abs(x1 - x0), abs(y1 - y0)
        if w < 15 or h < 13:
            return
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        size = max(7, min(12, int(min(w, h) * 0.45)))
        label = self.create_text(cx, cy, text=shape.pin, fill="#7fdfff",
                                  font=self._get_font(size), anchor="c")
        bbox = self.bbox(label)
        if bbox:
            bx0, by0, bx1, by1 = bbox
            chip = self.create_rectangle(bx0 - 3, by0 - 1, bx1 + 3, by1 + 1,
                                          fill="#0d1117", outline="#7fdfff")
            self.tag_raise(label)
            self._item_to_shape[chip] = ("shape", shape)
        self._item_to_shape[label] = ("shape", shape)

    def _draw_selection_highlight(self):
        cell = self.library.cells.get(self.cell_name)
        if cell is None:
            self.selected = None
            self.selected_multi = []
            return

        if self.selected:
            kind = self.selected[0]
            if kind == "vertex":
                _, shape, idx = self.selected
                if shape not in cell.shapes or idx >= len(shape.points):
                    self.selected = None
                else:
                    px, py = self.to_px(*shape.points[idx])
                    self.create_oval(px - 5, py - 5, px + 5, py + 5, outline="#ffcc00",
                                      width=2, tags="selection")
            elif kind == "edge":
                _, shape, (i, j) = self.selected
                if shape not in cell.shapes or i >= len(shape.points) or j >= len(shape.points):
                    self.selected = None
                else:
                    pa = self.to_px(*shape.points[i])
                    pb = self.to_px(*shape.points[j])
                    self.create_line(*pa, *pb, fill="#ffcc00", width=4, tags="selection")
                    for p in (pa, pb):
                        self.create_oval(p[0] - 4, p[1] - 4, p[0] + 4, p[1] + 4, fill="#ffcc00",
                                          outline="", tags="selection")
            else:
                _, shape = self.selected
                if kind == "shape" and shape not in cell.shapes:
                    self.selected = None
                elif kind in ("sref", "sref_label", "sref_reftext") and shape not in cell.srefs:
                    self.selected = None
                elif kind == "aref" and shape not in cell.arefs:
                    self.selected = None
                else:
                    self._draw_item_highlight(kind, shape)

        if self.selected_multi:
            still = []
            for kind, shape in self.selected_multi:
                if kind == "shape" and shape not in cell.shapes:
                    continue
                if kind == "sref" and shape not in cell.srefs:
                    continue
                if kind == "aref" and shape not in cell.arefs:
                    continue
                still.append((kind, shape))
                self._draw_item_highlight(kind, shape)
            self.selected_multi = still

    def _draw_item_highlight(self, kind, shape):
        """Dashed bounding-box highlight for a whole shape or sref
        selection -- shared by the single-selection and window-selected
        (multi) cases in _draw_selection_highlight()."""
        if kind in ("sref_label", "sref_reftext"):
            # highlight just the ref-des label, not the whole instance
            if kind == "sref_label":
                ax, ay = self._sref_label_anchor(shape)
            else:
                baked = self._refdes_baked_shape(shape)
                if baked is None:
                    return
                tf = self._sref_transform(shape)
                bx0, by0, bx1, by1 = baked.bbox()
                ax, ay = tf(((bx0 + bx1) / 2.0, (by0 + by1) / 2.0))
            px, py = self.to_px(ax, ay)
            self.create_rectangle(px - 16, py - 10, px + 16, py + 10,
                                   outline="#ffcc00", dash=(3, 2), width=2, tags="selection")
            return
        if kind == "sref":
            box = self._cell_bbox_safe(shape.cell_name)
            if box is not None:
                from ..core.library import _transform_bbox
                x1, y1, x2, y2 = _transform_bbox(box, shape)
            else:
                ox, oy = shape.origin
                x1 = y1 = ox - 5
                x2 = y2 = oy + 5
        elif kind == "aref":
            x1, y1, x2, y2 = self._aref_bbox(shape)
        else:
            x1, y1, x2, y2 = shape.bbox()

        p0 = self.to_px(x1, y1)
        p1 = self.to_px(x2, y2)
        self.create_rectangle(*p0, *p1, outline="#ffcc00", dash=(4, 2), width=2, tags="selection")
        for corner in [(p0[0], p0[1]), (p1[0], p0[1]), (p1[0], p1[1]), (p0[0], p1[1])]:
            cx, cy = corner
            self.create_rectangle(cx - 3, cy - 3, cx + 3, cy + 3, fill="#ffcc00",
                                   outline="", tags="selection")


def _cell_stamp_line(library, cell_name) -> str:
    """'\n  cell created ... modified ...' for an instance's target cell."""
    cell = library.cells.get(cell_name) if library is not None else None
    return f"\n  cell {cell.stamp_text()}" if cell is not None else ""


def _describe_one(kind, shape, library):
    """One-line (or short multi-line) human-readable summary of a single
    selected shape/sref -- shared by describe_selection() below for both
    a lone selection and each member of a window-selected group."""
    if kind == "sref" or isinstance(shape, SRef):
        mirror = "yes" if shape.x_reflection else "no"
        label_part = f"  label={shape.label!r}" if shape.label else ""
        pin_part = f"  pin={shape.pin!r}" if shape.pin else ""
        return (f"Cell Instance  cell={shape.cell_name!r}  "
                f"origin=({shape.origin[0]},{shape.origin[1]})  "
                f"rotation={shape.rotation:g}°  magnification={shape.magnification:g}  "
                f"mirror={mirror}{label_part}{pin_part}"
                f"{_cell_stamp_line(library, shape.cell_name)}")
    if kind == "aref" or isinstance(shape, ARef):
        mirror = "yes" if shape.x_reflection else "no"
        return (f"Array Instance  cell={shape.cell_name!r}  "
                f"origin=({shape.origin[0]},{shape.origin[1]})  "
                f"{shape.columns}x{shape.rows}  "
                f"col_spacing={shape.col_spacing:g}  row_spacing={shape.row_spacing:g}  "
                f"rotation={shape.rotation:g}°  magnification={shape.magnification:g}  "
                f"mirror={mirror}  ({shape.count} instances)"
                f"{_cell_stamp_line(library, shape.cell_name)}")
    if isinstance(shape, Path):
        return (f"Path  layer={_layer_label(library, shape.layer)}  "
                f"width={shape.width}  cap={shape.cap.value}  "
                f"points={len(shape.points)}")
    if isinstance(shape, Rectangle):
        x1, y1, x2, y2 = shape.bbox()
        pin_part = f"  pin={shape.pin!r}" if shape.pin else ""
        return (f"Rectangle  layer={_layer_label(library, shape.layer)}  "
                f"{x1},{y1} to {x2},{y2}  "
                f"size={x2 - x1}x{y2 - y1}{pin_part}")
    if isinstance(shape, Polygon):
        pin_part = f"  pin={shape.pin!r}" if shape.pin else ""
        return (f"Polygon  layer={_layer_label(library, shape.layer)}  "
                f"points={len(shape.points)}{pin_part}")
    if isinstance(shape, Text):
        return (f"Text  layer={_layer_label(library, shape.layer)}  "
                f"text={shape.text!r}  height={shape.height}  font={shape.font}  "
                f"rotation={shape.rotation:g}°")
    return f"{type(shape).__name__}  layer={_layer_label(library, shape.layer)}"


def describe_selection(canvas) -> str:
    """Human-readable properties of whatever is currently selected on
    ``canvas`` -- a single shape/sref, a single vertex/edge, a
    window-selected group, or nothing. Used by the GUI's Properties
    panel (see App._update_properties_panel) and the PROPS command-bar
    command, so both stay in sync with exactly one implementation."""
    library = canvas.library
    if canvas.selected_multi:
        n = len(canvas.selected_multi)
        lines = [f"{n} object(s) selected:"]
        cap = 25
        for kind, shape in canvas.selected_multi[:cap]:
            lines.append("  - " + _describe_one(kind, shape, library))
        if n > cap:
            lines.append(f"  ... and {n - cap} more")
        return "\n".join(lines)

    sel = canvas.selected
    if not sel:
        return "Nothing selected."

    kind = sel[0]
    if kind == "vertex":
        _, shape, idx = sel
        x, y = shape.points[idx]
        return (f"{type(shape).__name__} vertex #{idx}  point=({x},{y})\n"
                f"  (of) {_describe_one('shape', shape, library)}")
    if kind == "edge":
        _, shape, (i, j) = sel
        return (f"{type(shape).__name__} edge #{i}-{j}\n"
                f"  (of) {_describe_one('shape', shape, library)}")
    if kind in ("sref_label", "sref_reftext"):
        _, ref = sel
        where = ("baked Text (moves inside the cell)" if kind == "sref_reftext"
                 else f"floated at centre, offset={ref.label_offset}")
        return (f"Ref-des {ref.label!r} -- {where}\n"
                f"  (of) {_describe_one('sref', ref, library)}")
    _, shape = sel
    return _describe_one(kind, shape, library)


def _choose_from_list(parent, title, prompt, options):
    """A tiny modal listbox picker (simpledialog has no built-in list chooser)."""
    win = tk.Toplevel(parent)
    win.title(title)
    win.transient(parent)
    win.grab_set()
    tk.Label(win, text=prompt).pack(padx=8, pady=(8, 2))
    listbox = tk.Listbox(win, height=min(10, len(options)), exportselection=False)
    for opt in options:
        listbox.insert("end", opt)
    listbox.selection_set(0)
    listbox.pack(padx=8, pady=2, fill="both", expand=True)

    result = {"value": None}

    def on_ok(event=None):
        sel = listbox.curselection()
        if sel:
            result["value"] = listbox.get(sel[0])
        win.destroy()

    def on_cancel(event=None):
        win.destroy()

    listbox.bind("<Double-Button-1>", on_ok)
    btns = tk.Frame(win)
    btns.pack(pady=(0, 8))
    tk.Button(btns, text="OK", command=on_ok).pack(side="left", padx=4)
    tk.Button(btns, text="Cancel", command=on_cancel).pack(side="left", padx=4)
    win.bind("<Return>", on_ok)
    win.bind("<Escape>", on_cancel)

    win.update_idletasks()
    px = parent.winfo_rootx() + 40
    py = parent.winfo_rooty() + 40
    win.geometry(f"+{px}+{py}")
    parent.wait_window(win)
    return result["value"]


def _prompt_aref_params(parent):
    """Modal form for the array's columns/rows/spacing/rotation/
    magnification/mirror, used by LayoutCanvas._prompt_aref() (Create >
    Array Instance) once a cell has already been picked. Spacing is
    entered in mm (like every other on-screen length in this app) and
    converted to DBU here; returns a kwargs dict ready to splice into
    on_commit's extra dict, or None if cancelled."""
    win = tk.Toplevel(parent)
    win.title("Array Instance")
    win.transient(parent)
    win.grab_set()
    win.resizable(False, False)

    form = tk.Frame(win)
    form.pack(padx=10, pady=10)

    fields = [
        ("Columns:", tk.IntVar(value=2)),
        ("Rows:", tk.IntVar(value=1)),
        ("Column spacing (mm):", tk.DoubleVar(value=1.0)),
        ("Row spacing (mm):", tk.DoubleVar(value=1.0)),
        ("Rotation (degrees):", tk.DoubleVar(value=0.0)),
        ("Magnification:", tk.DoubleVar(value=1.0)),
    ]
    for row, (label, var) in enumerate(fields):
        tk.Label(form, text=label).grid(row=row, column=0, sticky="e", padx=4, pady=3)
        tk.Entry(form, textvariable=var, width=10).grid(row=row, column=1, sticky="w", padx=4, pady=3)
    (columns_var, rows_var, col_spacing_var, row_spacing_var,
     rotation_var, magnification_var) = (var for _, var in fields)

    mirror_var = tk.BooleanVar(value=False)
    tk.Checkbutton(form, text="Mirror (X reflection)", variable=mirror_var).grid(
        row=len(fields), column=0, columnspan=2, sticky="w", padx=4, pady=3)

    error_var = tk.StringVar(value="")
    tk.Label(form, textvariable=error_var, fg="red").grid(
        row=len(fields) + 1, column=0, columnspan=2, sticky="w", padx=4)

    result = {"value": None}

    def on_ok(event=None):
        try:
            columns = int(columns_var.get())
            rows = int(rows_var.get())
            col_spacing = mm_to_dbu(float(col_spacing_var.get()))
            row_spacing = mm_to_dbu(float(row_spacing_var.get()))
            rotation = float(rotation_var.get())
            magnification = float(magnification_var.get())
        except (tk.TclError, ValueError):
            error_var.set("All fields must be numbers.")
            return
        if columns < 1 or rows < 1:
            error_var.set("Columns and rows must be at least 1.")
            return
        if columns > 1 and col_spacing == 0:
            error_var.set("Column spacing must be nonzero when columns > 1.")
            return
        if rows > 1 and row_spacing == 0:
            error_var.set("Row spacing must be nonzero when rows > 1.")
            return
        if magnification <= 0:
            error_var.set("Magnification must be positive.")
            return
        result["value"] = {
            "columns": columns, "rows": rows,
            "col_spacing": col_spacing, "row_spacing": row_spacing,
            "rotation": rotation, "magnification": magnification,
            "x_reflection": mirror_var.get(),
        }
        win.destroy()

    def on_cancel(event=None):
        win.destroy()

    btns = tk.Frame(win)
    btns.pack(pady=(0, 10))
    tk.Button(btns, text="OK", command=on_ok).pack(side="left", padx=4)
    tk.Button(btns, text="Cancel", command=on_cancel).pack(side="left", padx=4)
    win.bind("<Return>", on_ok)
    win.bind("<Escape>", on_cancel)

    win.update_idletasks()
    px = parent.winfo_rootx() + 40
    py = parent.winfo_rooty() + 40
    win.geometry(f"+{px}+{py}")
    parent.wait_window(win)
    return result["value"]


# --- move/translate helpers (module-level, used by LayoutCanvas) ---------

def _dist_point_to_segment(px, py, ax, ay, bx, by):
    """Distance in pixel space from (px,py) to segment (ax,ay)-(bx,by)."""
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    cx, cy = ax + t * dx, ay + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def _geom_snapshot(kind, shape):
    """Capture the geometry a drag/move should be computed relative to."""
    if kind in ("sref", "aref") or isinstance(shape, (SRef, ARef, Text)):
        return ("origin", shape.origin)
    return ("points", list(shape.points))


def _apply_attachments(attached, dx, dy):
    """Move what a dragged track segment carries (see
    LayoutCanvas._via_attachments) by (dx, dy), relative to the snapshots
    taken when the drag began. A track meeting the via has its end moved;
    if its last leg runs ACROSS the move direction (parallel to the
    dragged segment) that leg slides with it, so the track stays square
    -- unless it's the track's only leg, which would tear it off its
    other end."""
    if not attached or (dx == 0 and dy == 0):
        if attached:
            for kind, obj, snap, k in attached:
                if kind == "shape":
                    _apply_translate(obj, snap, 0, 0)
                else:
                    obj.points = list(snap)
        return
    dl = math.hypot(dx, dy)
    for kind, obj, snap, k in attached:
        if kind == "shape":
            _apply_translate(obj, snap, dx, dy)
            continue
        pts = list(snap)
        ex, ey = pts[k]
        pts[k] = (int(round(ex + dx)), int(round(ey + dy)))
        nb = k + 1 if k == 0 else k - 1
        if len(pts) > 2:
            sx, sy = ex - snap[nb][0], ey - snap[nb][1]
            sl = math.hypot(sx, sy)
            if sl > 0 and abs(sx * dx + sy * dy) <= 0.01 * sl * dl:
                nx, ny = snap[nb]
                pts[nb] = (int(round(nx + dx)), int(round(ny + dy)))
        obj.points = pts


def _apply_translate(shape, snapshot, dx, dy):
    """Move a shape by (dx, dy) DBU, relative to its snapshot geometry
    (not cumulative — safe to call repeatedly during a drag)."""
    kind, value = snapshot
    if kind == "origin":
        ox, oy = value
        shape.origin = (int(round(ox + dx)), int(round(oy + dy)))
    else:
        shape.points = [(int(round(px + dx)), int(round(py + dy))) for px, py in value]


def _apply_rotate(points, angle_deg):
    """Rotate a list of (x, y) DBU points by angle_deg degrees
    counter-clockwise about their own centroid, rounding back to
    integer DBU. Used by rotate_selected() for Polygon/Rectangle/Path
    shapes -- Rectangle stores its 4 corners as plain points with no
    axis-aligned invariant enforced (see is_axis_aligned()), so an
    arbitrary-angle rotation here is safe."""
    cx = sum(p[0] for p in points) / len(points)
    cy = sum(p[1] for p in points) / len(points)
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    out = []
    for px, py in points:
        ox, oy = px - cx, py - cy
        rx = ox * cos_a - oy * sin_a
        ry = ox * sin_a + oy * cos_a
        out.append((int(round(cx + rx)), int(round(cy + ry))))
    return out


def _parse_points_str(text):
    pts = []
    for tok in text.replace(";", " ").split():
        tok = tok.replace(",", " ")
        parts = tok.split()
        if len(parts) != 2:
            raise ValueError(f"bad point {tok!r}, expected x,y")
        pts.append((int(round(float(parts[0]))), int(round(float(parts[1])))))
    return pts


def _points_to_str(points):
    return " ".join(f"{x},{y}" for x, y in points)


def increment_pin_str(pin: str) -> str:
    """The "next" pin after `pin`, for the click-to-increment pin-
    numbering tool (Edit > Number Pins...). A purely-numeric pin counts
    up ("1" -> "2", "9" -> "10"); anything else (a letter pin like "K",
    or blank) is left as-is, since there's no obvious next value to
    guess -- the operator just types the next one in that case."""
    if pin.isdigit():
        return str(int(pin) + 1)
    return pin


def _locked_refs(library, cell_name) -> set:
    """The ref-des locked in ``cell_name`` (Session.locked_parts' store)."""
    import json as _json
    try:
        d = _json.loads(library.tech_params.get("locked_parts") or "{}")
    except (ValueError, AttributeError):
        d = {}
    return set(d.get(cell_name) or []) if cell_name else set()


def _set_locked_refs(library, cell_name, refs):
    import json as _json
    try:
        d = _json.loads(library.tech_params.get("locked_parts") or "{}")
    except ValueError:
        d = {}
    if refs:
        d[cell_name] = sorted(refs, key=lambda r: (len(r), r))
    else:
        d.pop(cell_name, None)
    library.tech_params["locked_parts"] = _json.dumps(d)


def _rect_to_polygon_in_place(canvas, rect):
    """Swap ``rect`` for a Polygon with the same corners, layer, datatype
    and pin (LayoutCanvas._promote_rect_to_polygon) and point the canvas
    selection at the new polygon. Returns the polygon."""
    poly = canvas._promote_rect_to_polygon(rect)
    sel = getattr(canvas, "selected", None)
    if sel and len(sel) > 1 and sel[1] is rect:
        canvas.selected = ("shape", poly)
    multi = getattr(canvas, "selected_multi", None)
    if multi:
        canvas.selected_multi = [(k, poly if s is rect else s) for k, s in multi]
    return poly


def _open_edit_dialog(parent, kind, shape, on_done=None, checkpoint=None):
    """A small property-edit form for the selected shape or sref.
    `checkpoint`, if given, is called once -- right before the shape's
    fields are actually mutated -- so this edit can be undone."""
    win = tk.Toplevel(parent)
    win.title("Edit " + {"sref": "Cell Instance", "aref": "Array Instance"}.get(
        kind, type(shape).__name__))
    win.transient(parent)
    win.grab_set()

    entries = {}
    row = 0

    def add_field(label, value):
        nonlocal row
        tk.Label(win, text=label).grid(row=row, column=0, sticky="e", padx=6, pady=3)
        var = tk.StringVar(value=str(value))
        tk.Entry(win, textvariable=var, width=28).grid(row=row, column=1, padx=6, pady=3)
        entries[label] = var
        row += 1

    def add_layer_field(current):
        # A dropdown of the technology's actual layer stack ("N: name"),
        # so a shape's layer is picked from the real layers rather than
        # typed as a bare number. Still editable, so a raw number for a
        # layer outside the listed range remains accepted; on_ok() parses
        # the leading integer either way.
        nonlocal row
        tk.Label(win, text="Layer").grid(row=row, column=0, sticky="e", padx=6, pady=3)
        layers = parent.library.layers
        choices = [f"{n}: {layers[n].name}" for n in range(len(layers))]
        var = tk.StringVar(value=(choices[current] if 0 <= current < len(choices)
                                  else str(current)))
        ttk.Combobox(win, textvariable=var, width=26, values=choices).grid(
            row=row, column=1, padx=6, pady=3)
        entries["Layer"] = var
        row += 1

    error_var = tk.StringVar(value="")
    # set by the "Convert to Polygon" button on a Rectangle's form
    convert = {"to_polygon": False, "new": None}

    if kind == "shape":
        add_layer_field(shape.layer)
        if getattr(shape, "pin", "") and not isinstance(shape, (Text, Path)):
            # a numbered pad (an I/O pad from the I/O Pad Wizard) can be
            # locked as IO.<pin>: the canvas puts it back if it's moved,
            # edited or deleted, and the wizard leaves it
            pad_key = f"IO.{shape.pin}"
            lock_var = tk.BooleanVar(value=pad_key in _locked_refs(
                parent.library, getattr(parent, "cell_name", None)))
            entries["__padlock__"] = (pad_key, lock_var)
            entries["__padlock_cb__"] = ttk.Checkbutton(
                win, text=f"Locked (I/O pad {pad_key}: the canvas and the I/O Pad Wizard "
                "leave it)", variable=lock_var)
        if isinstance(shape, Rectangle):
            (x1, y1), _, (x2, y2), _ = shape.points
            add_field("X1", x1)
            add_field("Y1", y1)
            add_field("X2", x2)
            add_field("Y2", y2)
            add_field("Pin", shape.pin)
        elif isinstance(shape, Polygon):
            add_field("Points (x,y x,y ...)", _points_to_str(shape.points))
            add_field("Pin", shape.pin)
        elif isinstance(shape, Path):
            add_field("Points (x,y x,y ...)", _points_to_str(shape.points))
            add_field("Width", shape.width)
            add_field("Cap (round/square/flush)", shape.cap.value)
        elif isinstance(shape, Text):
            add_field("Text", shape.text)
            add_field("X", shape.origin[0])
            add_field("Y", shape.origin[1])
            add_field("Height", shape.height)
            add_field("Font (0-3)", shape.font)
        if "__padlock_cb__" in entries:
            entries.pop("__padlock_cb__").grid(row=row, column=0, columnspan=2, sticky="w",
                                               padx=6, pady=3)
            row += 1
    elif kind == "aref":
        tk.Label(win, text="Cell").grid(row=row, column=0, sticky="e", padx=6, pady=3)
        tk.Label(win, text=shape.cell_name).grid(row=row, column=1, sticky="w", padx=6, pady=3)
        row += 1
        add_field("X", shape.origin[0])
        add_field("Y", shape.origin[1])
        add_field("Columns", shape.columns)
        add_field("Rows", shape.rows)
        add_field("Column spacing (DBU)", shape.col_spacing)
        add_field("Row spacing (DBU)", shape.row_spacing)
        add_field("Rotation (deg)", shape.rotation)
        add_field("Magnification", shape.magnification)
        add_field("Mirror (0/1)", int(shape.x_reflection))
    else:  # sref
        tk.Label(win, text="Cell").grid(row=row, column=0, sticky="e", padx=6, pady=3)
        tk.Label(win, text=shape.cell_name).grid(row=row, column=1, sticky="w", padx=6, pady=3)
        row += 1
        # Per-instance annotation (e.g. a reference designator) -- unlike
        # editing a Text shape inside the referenced cell, this belongs
        # to just this one placement and follows it when moved. It's a
        # separate annotation next to the instance, not a replacement
        # for any ref-des Text baked into the referenced cell itself.
        add_field("Label", shape.label)
        add_field("Label Size (px)", shape.label_height)
        add_field("Label Offset X (DBU)", shape.label_offset[0])
        add_field("Label Offset Y (DBU)", shape.label_offset[1])
        add_field("X", shape.origin[0])
        add_field("Y", shape.origin[1])
        add_field("Rotation (deg)", shape.rotation)
        add_field("Magnification", shape.magnification)
        add_field("Mirror (0/1)", int(shape.x_reflection))
        # This placement's own pin name (SRef.pin) -- a die pin or lead
        # placed from a shared pad-cell template, e.g. by the Chip
        # Wizard. Numbers or names ("E", "B", "C") both work: pins are
        # matched as text against the netlist.
        add_field("Pin", getattr(shape, "pin", ""))
        # Lock: the part stays where it is -- Auto Place keeps it, the
        # router's nudge pass never moves it and the canvas puts it back
        # (stored per cell by ref-des, as LOCK / Session.lock_parts do)
        lock_var = tk.BooleanVar(value=bool(shape.label) and shape.label in
                                 _locked_refs(parent.library, getattr(parent, "cell_name", None)))
        entries["__lock__"] = lock_var
        ttk.Checkbutton(win, text="Locked (Auto Place, the router's nudge and the canvas "
                        "leave it where it is; needs a Label)",
                        variable=lock_var).grid(row=row, column=0, columnspan=2, sticky="w",
                                                padx=6, pady=3)
        row += 1

    def on_ok(event=None):
        try:
            if checkpoint:
                checkpoint()
            if kind == "shape":
                pad_lock = entries.get("__padlock__")
                cname = getattr(parent, "cell_name", None)
                if pad_lock and cname:
                    key, var = pad_lock
                    refs = _locked_refs(parent.library, cname)
                    was, want = key in refs, bool(var.get())
                    (refs.add if want else refs.discard)(key)
                    _set_locked_refs(parent.library, cname, refs)
                    if was and want:
                        # still locked: the pad stays as it is
                        win.destroy()
                        if on_done:
                            on_done()
                        return
                shape.layer = int(str(entries["Layer"].get()).split(":", 1)[0].strip())
                if isinstance(shape, Rectangle):
                    x1 = float(entries["X1"].get())
                    y1 = float(entries["Y1"].get())
                    x2 = float(entries["X2"].get())
                    y2 = float(entries["Y2"].get())
                    x1, x2 = sorted((x1, x2))
                    y1, y2 = sorted((y1, y2))
                    x1, x2, y1, y2 = int(round(x1)), int(round(x2)), int(round(y1)), int(round(y2))
                    shape.points = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                    shape.pin = entries["Pin"].get().strip()
                    if convert["to_polygon"] and hasattr(parent, "_promote_rect_to_polygon"):
                        convert["new"] = _rect_to_polygon_in_place(parent, shape)
                elif isinstance(shape, Polygon):
                    pts = _parse_points_str(entries["Points (x,y x,y ...)"].get())
                    if len(pts) < 3:
                        raise ValueError("polygon needs at least 3 points")
                    if len(pts) > 200:
                        raise ValueError("polygon max is 200 points")
                    shape.points = pts
                    shape.pin = entries["Pin"].get().strip()
                elif isinstance(shape, Path):
                    pts = _parse_points_str(entries["Points (x,y x,y ...)"].get())
                    if len(pts) < 2:
                        raise ValueError("path needs at least 2 points")
                    if len(pts) > 200:
                        raise ValueError("path max is 200 points")
                    shape.points = pts
                    shape.width = int(round(float(entries["Width"].get())))
                    shape.cap = PathCap(entries["Cap (round/square/flush)"].get().strip().lower())
                elif isinstance(shape, Text):
                    shape.text = entries["Text"].get()
                    shape.origin = (int(round(float(entries["X"].get()))),
                                     int(round(float(entries["Y"].get()))))
                    shape.height = int(round(float(entries["Height"].get())))
                    font = int(entries["Font (0-3)"].get())
                    if not (0 <= font <= 3):
                        raise ValueError("font must be 0-3")
                    shape.font = font
            elif kind == "aref":
                shape.origin = (int(round(float(entries["X"].get()))),
                                 int(round(float(entries["Y"].get()))))
                columns = int(entries["Columns"].get())
                rows = int(entries["Rows"].get())
                col_spacing = float(entries["Column spacing (DBU)"].get())
                row_spacing = float(entries["Row spacing (DBU)"].get())
                if columns < 1 or rows < 1:
                    raise ValueError("columns/rows must be at least 1")
                if columns > 1 and col_spacing == 0:
                    raise ValueError("column spacing must be nonzero when columns > 1")
                if rows > 1 and row_spacing == 0:
                    raise ValueError("row spacing must be nonzero when rows > 1")
                shape.columns = columns
                shape.rows = rows
                shape.col_spacing = col_spacing
                shape.row_spacing = row_spacing
                shape.rotation = float(entries["Rotation (deg)"].get())
                mag = float(entries["Magnification"].get())
                if mag <= 0:
                    raise ValueError("magnification must be positive")
                shape.magnification = mag
                shape.x_reflection = bool(int(entries["Mirror (0/1)"].get()))
            else:  # sref
                old_label = shape.label
                new_label = entries["Label"].get().strip()
                want_lock = bool(entries["__lock__"].get())
                if want_lock and not new_label:
                    raise ValueError("a part needs a Label (ref-des) to be locked")
                cname = getattr(parent, "cell_name", None)
                if cname:
                    refs = _locked_refs(parent.library, cname)
                    refs.discard(old_label)
                    refs.discard(new_label)
                    if want_lock:
                        refs.add(new_label)
                    _set_locked_refs(parent.library, cname, refs)
                shape.label = entries["Label"].get()
                shape.pin = entries["Pin"].get().strip()
                label_height = int(round(float(entries["Label Size (px)"].get())))
                if label_height <= 0:
                    raise ValueError("label size must be positive")
                shape.label_height = label_height
                shape.label_offset = (
                    int(round(float(entries["Label Offset X (DBU)"].get()))),
                    int(round(float(entries["Label Offset Y (DBU)"].get()))),
                )
                shape.origin = (int(round(float(entries["X"].get()))),
                                 int(round(float(entries["Y"].get()))))
                # A connector/header just given its ref-des (J1, P2, ...)
                # with the label still at the default centre: put it
                # beside pin 1 instead.
                if (shape.label != old_label and tuple(shape.label_offset) == (0, 0)
                        and is_connector_refdes(shape.label)):
                    lib = getattr(parent, "library", None)
                    off = refdes_pin1_offset(lib, shape) if lib is not None else None
                    if off is not None:
                        shape.label_offset = off
                shape.rotation = float(entries["Rotation (deg)"].get())
                mag = float(entries["Magnification"].get())
                if mag <= 0:
                    raise ValueError("magnification must be positive")
                shape.magnification = mag
                shape.x_reflection = bool(int(entries["Mirror (0/1)"].get()))
        except Exception as exc:
            convert["to_polygon"] = False
            error_var.set(str(exc))
            return
        win.destroy()
        if on_done:
            on_done()
        if convert["new"] is not None:
            # carry on editing it as a polygon (its points can now be changed)
            parent.after(0, lambda: _open_edit_dialog(parent, "shape", convert["new"],
                                                      on_done=on_done, checkpoint=checkpoint))

    def on_cancel(event=None):
        win.destroy()

    def on_to_polygon():
        convert["to_polygon"] = True
        on_ok()

    tk.Label(win, textvariable=error_var, fg="#c0392b").grid(
        row=row, column=0, columnspan=2, padx=6, pady=(0, 3))
    row += 1
    btns = tk.Frame(win)
    btns.grid(row=row, column=0, columnspan=2, pady=(2, 8))
    tk.Button(btns, text="OK", command=on_ok).pack(side="left", padx=4)
    tk.Button(btns, text="Cancel", command=on_cancel).pack(side="left", padx=4)
    if kind == "shape" and isinstance(shape, Rectangle) and hasattr(parent, "_promote_rect_to_polygon"):
        tk.Button(btns, text="Convert to Polygon", command=on_to_polygon).pack(side="left", padx=(12, 4))
    win.bind("<Return>", on_ok)
    win.bind("<Escape>", on_cancel)

    win.update_idletasks()
    px = parent.winfo_rootx() + 40
    py = parent.winfo_rooty() + 40
    win.geometry(f"+{px}+{py}")
    parent.wait_window(win)

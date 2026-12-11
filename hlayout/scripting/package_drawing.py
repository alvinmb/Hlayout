# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Package drawing generator.

The customer-facing outline drawing of the finished hybrid: the package's
outside size, the code markings on the lid, a pin-1 circle and the pin
function table, on the standard drawing sheet (generate_drawing_sheet()):

    PKGDWG              (the drawing; PRINT / export this)
      +- PKG_SHEET      generate_drawing_sheet() -- border + title block
      +- PKG_VIEW       TOP VIEW (outline, lid, pin-1 circle, markings, width
      |                 dimension; the pins are under the lid, so they are
      |                 hidden unless pin_outlines=True) and, under it,
      |                 SIDE VIEW (body, lid, pins; length, height, pin
      |                 length and pin pitch dimensions)
      +- PKG_PINTABLE   generate_pin_function_table()

The package is the placed cell in the design whose instances / shapes
carry numbered pins (e.g. 30_PIN_pkg with its Header_Pin_Round pins 1..30);
pass package_cell= to pick one by name. The top view is drawn from the
package cell's own geometry, in its own coordinates (unrotated).

The side view needs heights a 2D layout doesn't have -- body_height_mm,
lid_height_mm and pin_length_mm come from the settings (check them
against the package datasheet); the pin diameter defaults to the
smallest circle in the pin cell.

Markings and the pin-1 circle are drawn at their real size on the lid
(marking_mm, pin1_dia_mm are real millimetres); everything else -- line
widths, dimension text, arrows, pin numbers, labels -- is paper size and
is divided by the scale, the same convention as the assembly drawing.
The scale is the largest standard scale that fits.

Pin functions come from, in order: pin_functions= / the saved package
settings, the Assembly Drawing's saved pin functions, then the netlist
(the net on IO.<pin> or on a connector pin J<n>.<pin>). The settings are
saved with the design, so a bare PKGDRAW rebuilds the last drawing.
"""

from __future__ import annotations

import json
import math
import re
from typing import Optional

from ..core.errors import LayoutError
from ..core.units import mm_to_dbu

PACKAGE_SETTINGS_KEY = "package_drawing"

DEFAULT_PACKAGE_SETTINGS = {
    "cell_name": "PKGDWG",
    "design_cell": None,          # None = library.top_cell_name
    "package_cell": None,         # None = the placed cell with numbered pins
    "layer": None,                # None = Assembly Drawing layer, else Top View result layer
    "line_layer": None,           # None = same as layer
    # sheet (generate_drawing_sheet)
    "size": "A3",
    "orientation": "landscape",
    "margin_mm": 10.0,
    "title_block_height_mm": 45.0,
    "title_text_mm": 3.0,
    "sheet_line_mm": 0.5,
    "gap_mm": 8.0,
    "title": "", "dwg_no": "", "issue": "",
    "drawn_by": "", "drawn_date": "",
    "checked_by": "", "checked_date": "",
    "approved_by": "", "approved_date": "",
    # views
    "scale": None,                # None = largest standard scale that fits
    "view_line_mm": 0.35,
    "label_text_mm": 3.5,         # TOP VIEW / SIDE VIEW / notes
    "side_view": True,
    # top view content
    "pin_outlines": False,        # pins are under the lid -- off for an outline drawing
    "pin_numbers": False,
    "pin_number_mm": 2.0,         # paper
    "pin1_marker": True,
    "pin1_dia_mm": 1.0,           # real, on the lid
    "pin1_filled": False,
    "pin1_xy_mm": None,           # [x, y] in package mm; None = just inboard of pin 1
    "markings": ["PART No", "YYWW"],
    "marking_mm": 1.5,            # real character height on the lid
    "marking_offset_mm": [0.0, 0.0],
    # side view heights (real; from the datasheet -- 2D has no heights)
    "body_height_mm": 3.5,
    "lid_height_mm": 0.5,
    "lid_margin_mm": None,        # None = the package's inner outline, else 1.0
    "pin_length_mm": 4.5,         # 0 = leadless
    "pin_dia_mm": None,           # None = smallest circle in the pin cell
    # dimensions (paper)
    "dimensions": True,
    "pitch_dimension": True,      # pin 1 - pin 2 pitch, and pin row spacing
    "dim_text_mm": 2.5,
    "dim_line_mm": 0.18,
    "dim_gap_mm": 10.0,           # outline to the first dimension line
    "dim_step_mm": 8.0,           # between dimension tiers
    "arrow_mm": 2.5,
    "dim_decimals": 2,
    "dim_tolerance": "",          # e.g. "±0.1", appended to every value
    "notes": ["ALL DIMENSIONS IN mm"],
    # pin function table
    "pin_table": True,
    "pins_per_group": 10,
    "pin_functions": None,        # {pin: "function"}
    "table_text_mm": 2.5,
    "table_line_mm": 0.25,
    "layout": "auto",             # "auto" | "side" | "bottom"
}

#: house-style fields seeded from the Assembly Drawing until this design
#: has its own package settings
_HOUSE_KEYS = ("margin_mm", "title_block_height_mm", "title_text_mm", "sheet_line_mm",
               "drawn_by", "checked_by", "approved_by", "table_text_mm", "table_line_mm",
               "layer", "line_layer", "design_cell")

_PART_NAMES = ("SHEET", "VIEW", "PINTABLE")

# generate_pin_function_table() sizes at its own 150 DBU text height
_GEN_TEXT_DBU = 150.0
_PIN_ROW, _PIN_COLS = 250.0, (800.0, 2000.0)

_PKG_NAME = (re.compile(r"(\d+)[ _-]?PIN", re.I),
             re.compile(r"(?:LCC|CFP|DIP|SOIC|QFP|FP|PKG|KOVAR)", re.I))


# --- settings ----------------------------------------------------------------

def load_package_settings(library) -> dict:
    """Package drawing settings, complete: factory defaults, the Assembly
    Drawing's house-style fields (only while this design has no package
    settings of its own), then this design's saved package settings."""
    out = json.loads(json.dumps(DEFAULT_PACKAGE_SETTINGS))
    raw = library.tech_params.get(PACKAGE_SETTINGS_KEY)
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = None
    if not isinstance(data, dict):
        try:
            from .assembly import load_assembly_settings
            asm = load_assembly_settings(library)
            out.update({k: asm[k] for k in _HOUSE_KEYS if k in asm and asm[k] not in (None, "")})
        except Exception:
            pass
    else:
        out.update({k: v for k, v in data.items() if k in DEFAULT_PACKAGE_SETTINGS})
    if isinstance(out.get("pin_functions"), dict):
        out["pin_functions"] = {int(k): str(v) for k, v in out["pin_functions"].items()}
    if isinstance(out.get("markings"), str):
        out["markings"] = out["markings"].split("|")
    if isinstance(out.get("notes"), str):
        out["notes"] = out["notes"].split("|")
    return out


def save_package_settings(library, settings: dict) -> None:
    cur = load_package_settings(library)
    cur.update({k: v for k, v in (settings or {}).items() if k in DEFAULT_PACKAGE_SETTINGS})
    if isinstance(cur.get("pin_functions"), dict):
        cur["pin_functions"] = {str(k): v for k, v in cur["pin_functions"].items()}
    library.tech_params[PACKAGE_SETTINGS_KEY] = json.dumps(cur)


# --- package geometry ---------------------------------------------------------

def _pin_no(pin) -> Optional[int]:
    p = str(pin or "").strip()
    return int(p) if p.isdigit() else None


def _rings(shape):
    """Closed outlines [(x, y), ...] of one shape (Text gives none)."""
    from ..core.maskops import shape_to_shapely
    from ..core.shapes import Text
    if isinstance(shape, Text):
        return []
    try:
        g = shape_to_shapely(shape)
    except Exception:
        return []
    out = []
    polys = getattr(g, "geoms", [g])
    for p in polys:
        if p.is_empty or not hasattr(p, "exterior"):
            continue
        out.append(list(p.exterior.coords))
        out.extend(list(r.coords) for r in p.interiors)
    return out


def _flat_rings(lib, cell_name, xf=None, depth=0):
    """Every outline in a cell and its sub-cells, mapped by `xf`."""
    from ..core.maskops import _compose_transforms, _sref_point_transform
    cell = lib.cells.get(cell_name)
    if cell is None or depth > 32:
        return []
    out = []
    for sh in cell.shapes:
        for ring in _rings(sh):
            out.append([xf(p) for p in ring] if xf else ring)
    for r in cell.srefs:
        out.extend(_flat_rings(lib, r.cell_name,
                               _compose_transforms(xf, _sref_point_transform(r)), depth + 1))
    return out


def _bbox(rings):
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def _dedupe(rings):
    seen, out = set(), []
    for r in rings:
        key = frozenset((round(x), round(y)) for x, y in r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def package_pins(lib, cell_name) -> list:
    """The numbered pins of a package cell, sorted by number:
    [{"num", "centre", "rings", "radius", "dia_min"}] -- from instances with
    a numeric pin (Header_Pin_Round pins) and shapes with a numeric pin."""
    from ..core.maskops import _sref_point_transform
    cell = lib.cells.get(cell_name)
    if cell is None:
        return []
    pins = {}
    for r in cell.srefs:
        n = _pin_no(getattr(r, "pin", ""))
        if n is None:
            continue
        rings = _dedupe(_flat_rings(lib, r.cell_name, _sref_point_transform(r)))
        if not rings:
            continue
        pins[n] = rings
    for sh in cell.shapes:
        n = _pin_no(getattr(sh, "pin", ""))
        if n is None:
            continue
        pins.setdefault(n, [])
        pins[n] = _dedupe(pins[n] + _rings(sh))
    out = []
    for n in sorted(pins):
        b = _bbox(pins[n])
        if b is None:
            continue
        dias = [min(_bbox([r])[2] - _bbox([r])[0], _bbox([r])[3] - _bbox([r])[1])
                for r in pins[n]]
        out.append({"num": n, "centre": ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0),
                    "rings": pins[n], "radius": max(b[2] - b[0], b[3] - b[1]) / 2.0,
                    "dia_min": min(dias)})
    return out


def package_body(lib, cell_name):
    """(outlines, bbox) of the package itself -- its own shapes and any
    un-numbered sub-cells (a lid, a seal ring), not its pins."""
    from ..core.maskops import _compose_transforms, _sref_point_transform
    cell = lib.cells[cell_name]
    rings = []
    for sh in cell.shapes:
        if _pin_no(getattr(sh, "pin", "")) is None:
            rings.extend(_rings(sh))
    for r in cell.srefs:
        if _pin_no(getattr(r, "pin", "")) is None:
            rings.extend(_flat_rings(lib, r.cell_name,
                                     _compose_transforms(None, _sref_point_transform(r))))
    rings = _dedupe(rings)
    box = _bbox(rings)
    return rings, box


def find_package_cell(lib, design_cell) -> Optional[str]:
    """The cell placed in `design_cell` that is the package: one with at
    least two numbered pins, preferring a package-like name, then the
    biggest. The design cell itself if it has numbered pins and nothing
    placed in it does. None if nothing qualifies."""
    cell = lib.cells.get(design_cell)
    if cell is None:
        return None
    cands = []
    for name in {r.cell_name for r in cell.srefs}:
        n = sum(1 for r in lib.cells[name].srefs if _pin_no(getattr(r, "pin", "")) is not None) \
            if name in lib.cells else 0
        if n >= 2:
            x0, y0, x1, y1 = lib.cell_bbox(name)
            named = any(p.search(name) for p in _PKG_NAME)
            cands.append((named, (x1 - x0) * (y1 - y0), name))
    if cands:
        return max(cands)[2]
    if len(package_pins(lib, design_cell)) >= 2:
        return design_cell
    return None


# --- pin functions --------------------------------------------------------------

def pins_from_netlist(library, pin_count: int) -> dict:
    """{pin: net} from the design's net names: the net on I/O pad IO.<pin>,
    else on a connector pin (J30.<pin> ...)."""
    try:
        from ..io.techfile import load_net_names
        names = load_net_names(library)
    except Exception:
        return {}
    out, conn = {}, {}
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
            and not str(n).lower().startswith("unconnected")}


def resolve_pin_functions(library, st, pin_count) -> tuple:
    """(functions, source) -- see the module docstring for the order."""
    if st.get("pin_functions"):
        return dict(st["pin_functions"]), "settings"
    try:
        from .assembly import load_assembly_settings
        fns = load_assembly_settings(library).get("pin_functions") or {}
    except Exception:
        fns = {}
    if fns:
        return {int(k): v for k, v in fns.items()}, "assembly drawing"
    fns = pins_from_netlist(library, pin_count)
    return fns, ("netlist" if fns else "none")


# --- drawing primitives -----------------------------------------------------------

class _Pen:
    """Draws into one cell on one layer, with paper sizes converted to
    DBU at the drawing scale (P(mm))."""

    def __init__(self, cell, layer, line_layer, scale, st):
        self.c, self.layer, self.line_layer = cell, layer, line_layer
        self.scale, self.st = scale, st
        self.w_view = self.P(st["view_line_mm"])
        self.w_dim = self.P(st["dim_line_mm"])

    def P(self, mm):
        return mm_to_dbu(mm) / self.scale

    # lines ------------------------------------------------------------------
    def ring(self, pts, width=None):
        pts = [(round(x), round(y)) for x, y in pts]
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        self.c.add_path(self.line_layer, pts, max(1, round(width or self.w_view)), cap="round")

    def line(self, a, b, width=None):
        self.c.add_path(self.line_layer, [(round(a[0]), round(a[1])), (round(b[0]), round(b[1]))],
                        max(1, round(width or self.w_dim)), cap="flush")

    def rect(self, x0, y0, x1, y1, width=None):
        self.ring([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], width)

    # text ---------------------------------------------------------------------
    @staticmethod
    def text_w(s, h):
        return 0.6 * h * max(len(s), 1)

    def text(self, x, y, s, h):
        self.c.add_text(self.layer, (round(x), round(y)), s, height=max(1, round(h)))

    def ctext(self, cx, cy, s, h):
        self.text(cx - self.text_w(s, h) / 2.0, cy - h / 2.0, s, h)

    # dimensions -----------------------------------------------------------------
    def fmt(self, dbu):
        v = f"{abs(dbu) / 1000.0:.{int(self.st['dim_decimals'])}f}"
        return v + (self.st.get("dim_tolerance") or "")

    def arrow(self, tip, d):
        L = self.P(self.st["arrow_mm"])
        W = L / 3.0
        px, py = -d[1], d[0]
        bx, by = tip[0] - d[0] * L, tip[1] - d[1] * L
        self.c.add_polygon(self.line_layer, [
            (round(tip[0]), round(tip[1])),
            (round(bx + px * W / 2), round(by + py * W / 2)),
            (round(bx - px * W / 2), round(by - py * W / 2))])

    def _dim_line(self, a, b, d):
        """Dimension line a->b (unit direction d), arrows at both ends --
        inside when there's room, else outside with short tails."""
        L = self.P(self.st["arrow_mm"])
        span = math.hypot(b[0] - a[0], b[1] - a[1])
        if span >= 2.5 * L:
            self.line(a, b)
            self.arrow(a, (-d[0], -d[1]))
            self.arrow(b, d)
            return True
        self.line((a[0] - d[0] * 2 * L, a[1] - d[1] * 2 * L), (b[0] + d[0] * 2 * L, b[1] + d[1] * 2 * L))
        self.arrow(a, d)
        self.arrow(b, (-d[0], -d[1]))
        return False

    def hdim(self, xa, ya, xb, yb, y_line, value=None):
        """Horizontal dimension between points a and b, line at y_line;
        text above the line, centred (beside it when it won't fit)."""
        if xb < xa:
            xa, ya, xb, yb = xb, yb, xa, ya
        g, o = self.P(1.0), self.P(2.0)
        for x, y in ((xa, ya), (xb, yb)):
            s = 1 if y_line > y else -1
            self.line((x, y + s * g), (x, y_line + s * o))
        self._dim_line((xa, y_line), (xb, y_line), (1, 0))
        t = self.fmt(xb - xa) if value is None else value
        h = self.P(self.st["dim_text_mm"])
        tw = self.text_w(t, h)
        if tw + self.P(2) <= xb - xa:
            self.text((xa + xb) / 2.0 - tw / 2.0, y_line + self.P(1.0), t, h)
        else:
            self.text(xb + self.P(self.st["arrow_mm"]) * 2 + self.P(1.0), y_line + self.P(1.0), t, h)

    def vdim(self, xa, ya, xb, yb, x_line, value=None):
        """Vertical dimension between a and b, line at x_line; text
        horizontal (unidirectional) beside the line, outboard."""
        if yb < ya:
            xa, ya, xb, yb = xb, yb, xa, ya
        g, o = self.P(1.0), self.P(2.0)
        right = x_line > max(xa, xb)
        for x, y in ((xa, ya), (xb, yb)):
            s = 1 if x_line > x else -1
            self.line((x + s * g, y), (x_line + s * o, y))
        inside = self._dim_line((x_line, ya), (x_line, yb), (0, 1))
        t = self.fmt(yb - ya) if value is None else value
        h = self.P(self.st["dim_text_mm"])
        tw = self.text_w(t, h)
        cy = (ya + yb) / 2.0 if inside else yb + self.P(self.st["arrow_mm"]) * 2 + h
        tx = x_line + self.P(1.5) if right else x_line - self.P(1.5) - tw
        self.text(tx, cy - h / 2.0, t, h)


def _outward(p, box):
    """Unit normal of the bounding-box edge nearest point p."""
    x, y = p
    d = ((x - box[0], (-1, 0)), (box[2] - x, (1, 0)), (y - box[1], (0, -1)), (box[3] - y, (0, 1)))
    return min(d, key=lambda t: t[0])[1]


# --- the views ---------------------------------------------------------------------

def _build_views(session, view_name, layer, line_layer, pkg, st, scale) -> dict:
    """Build PKG_VIEW at `scale`: top view and (optionally) side view
    under it. Returns facts for the report."""
    lib = session.library
    if view_name in lib.cells:
        lib.delete_cell(view_name)
    cell = lib.new_cell(view_name)
    pen = _Pen(cell, layer, line_layer, scale, st)
    P = pen.P
    warnings = []

    body_rings, box = package_body(lib, pkg)
    pins = package_pins(lib, pkg)
    if box is None:
        box = _bbox([r for p in pins for r in p["rings"]])
        body_rings = [[(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]]
    bx0, by0, bx1, by1 = box
    bcx, bcy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
    dims = bool(st["dimensions"])
    gap, step = P(st["dim_gap_mm"]), P(st["dim_step_mm"])
    lab_h = P(st["label_text_mm"])

    # ---- TOP VIEW -------------------------------------------------------------
    for r in body_rings:
        pen.ring(r)
    if st["pin_outlines"]:
        for p in pins:
            for r in p["rings"]:
                pen.ring(r)
    # pin numbers just inboard of each pin (outboard they fall on the
    # lid / seal-ring lines)
    num_ext = {}
    if st["pin_numbers"]:
        h = P(st["pin_number_mm"])
        for p in pins:
            t = str(p["num"])
            nx, ny = _outward(p["centre"], box)
            ext = pen.text_w(t, h) if nx else h
            num_ext[p["num"]] = ext
            d = p["radius"] + P(0.8) + ext / 2.0
            pen.ctext(p["centre"][0] - nx * d, p["centre"][1] - ny * d, t, h)

    pin1 = next((p for p in pins if p["num"] == 1), None)
    if st["pin1_marker"]:
        rr = mm_to_dbu(st["pin1_dia_mm"]) / 2.0
        if st.get("pin1_xy_mm"):
            c = (mm_to_dbu(st["pin1_xy_mm"][0]), mm_to_dbu(st["pin1_xy_mm"][1]))
        elif pin1 is not None:
            # inboard of pin 1, past its number
            nx, ny = _outward(pin1["centre"], box)
            d = pin1["radius"] + mm_to_dbu(0.5) + rr
            if 1 in num_ext:
                d += P(0.8) + num_ext[1] + P(0.8)
            c = (pin1["centre"][0] - nx * d, pin1["centre"][1] - ny * d)
        else:
            c = None
            warnings.append("pin-1 circle skipped: the package has no pin 1")
        if c is not None:
            if st["pin1_filled"]:
                cell.add_circle(line_layer, (round(c[0]), round(c[1])), round(rr), segments=48)
            else:
                pts = [(c[0] + rr * math.cos(2 * math.pi * i / 48),
                        c[1] + rr * math.sin(2 * math.pi * i / 48)) for i in range(48)]
                pen.ring(pts)

    marks = [m for m in (st.get("markings") or []) if str(m).strip()]
    if marks:
        mh = mm_to_dbu(st["marking_mm"])
        pitch = mh * 1.6
        ox, oy = (mm_to_dbu(v) for v in (st.get("marking_offset_mm") or (0, 0)))
        top_y = bcy + oy + pitch * (len(marks) - 1) / 2.0
        for i, m in enumerate(marks):
            pen.ctext(bcx + ox, top_y - i * pitch, str(m), mh)
            if pen.text_w(str(m), mh) > (bx1 - bx0) * 0.9:
                warnings.append(f"marking {m!r} is wider than the lid at {st['marking_mm']:g} mm")

    # dimensions: overall width on the right; pitch and row spacing
    facts = {"width_mm": (by1 - by0) / 1000.0, "length_mm": (bx1 - bx0) / 1000.0,
             "pins": len(pins)}
    if dims:
        pen.vdim(bx1, by0, bx1, by1, bx1 + gap + (step if not st["side_view"] else 0))
        if st["side_view"] is False:
            pen.hdim(bx0, by0, bx1, by0, by0 - gap - step)
        p2 = next((p for p in pins if p["num"] == 2), None)
        if st["pitch_dimension"] and st["pin_outlines"] and pin1 and p2:
            (x1, y1), (x2, y2) = pin1["centre"], p2["centre"]
            horiz = abs(x2 - x1) >= abs(y2 - y1)
            if horiz:
                below = y1 < bcy
                yl = (by0 - gap) if below else (by1 + gap)
                pen.hdim(x1, y1, x2, y1, yl)
                facts["pitch_mm"] = abs(x2 - x1) / 1000.0
            else:
                left = x1 < bcx
                xl = (bx0 - gap) if left else (bx1 + gap)
                pen.vdim(x1, y1, x1, y2, xl)
                facts["pitch_mm"] = abs(y2 - y1) / 1000.0
            # row spacing: pin 1 to the farthest pin level with it
            tol = max(pin1["radius"], 1.0)
            if horiz:
                across = [p for p in pins if abs(p["centre"][0] - x1) <= tol and p is not pin1]
                if across:
                    q = max(across, key=lambda p: abs(p["centre"][1] - y1))
                    xl = (bx0 - gap) if x1 < bcx else (bx1 + gap + step)
                    pen.vdim(x1, y1, x1, q["centre"][1], xl)
                    facts["row_spacing_mm"] = abs(q["centre"][1] - y1) / 1000.0
            else:
                across = [p for p in pins if abs(p["centre"][1] - y1) <= tol and p is not pin1]
                if across:
                    q = max(across, key=lambda p: abs(p["centre"][0] - x1))
                    yl = (by1 + gap) if y1 > bcy else (by0 - gap)
                    pen.hdim(x1, y1, q["centre"][0], y1, yl)
                    facts["row_spacing_mm"] = abs(q["centre"][0] - x1) / 1000.0

    # label under everything drawn so far
    vb = lib.cell_bbox(view_name)
    label_y = vb[1] - P(3.0) - lab_h
    pen.ctext(bcx, label_y + lab_h / 2.0, "TOP VIEW", lab_h)

    # ---- SIDE VIEW (front: looking at the pin-1 edge, length along X) -----------
    if st["side_view"]:
        H = mm_to_dbu(st["body_height_mm"])
        Hl = mm_to_dbu(st["lid_height_mm"])
        Lp = mm_to_dbu(st["pin_length_mm"])
        if H <= 0:
            raise LayoutError("body_height_mm must be above zero for the side view")
        z_top = label_y - P(st["gap_mm"]) - (gap if dims else 0)
        z0 = z_top - H - Hl                       # view y of the package underside
        pen.rect(bx0, z0, bx1, z0 + H)
        if Hl > 0:
            if st.get("lid_margin_mm") is not None:
                m = mm_to_dbu(st["lid_margin_mm"])
                lx0, lx1 = bx0 + m, bx1 - m
            else:
                inner = [b for b in (_bbox([r]) for r in body_rings)
                         if b[0] > bx0 + 1 and b[2] < bx1 - 1]
                if inner:
                    ib = max(inner, key=lambda b: b[2] - b[0])
                    lx0, lx1 = ib[0], ib[2]
                else:
                    lx0, lx1 = bx0 + mm_to_dbu(1.0), bx1 - mm_to_dbu(1.0)
            pen.rect(lx0, z0 + H, lx1, z0 + H + Hl)
        if Lp > 0 and pins:
            dia = mm_to_dbu(st["pin_dia_mm"]) if st.get("pin_dia_mm") else \
                min(p["dia_min"] for p in pins)
            xs = sorted({round(p["centre"][0] / 10.0) * 10 for p in pins})
            for x in xs:
                pen.rect(x - dia / 2.0, z0 - Lp, x + dia / 2.0, z0)
            facts["pin_dia_mm"] = dia / 1000.0
        facts.update(height_mm=(H + Hl) / 1000.0, pin_length_mm=Lp / 1000.0)
        if dims:
            bottom = z0 - Lp
            pen.vdim(bx1, z0, bx1, z0 + H + Hl, bx1 + gap)
            if Hl > 0:
                pen.vdim(bx1, z0, bx1, z0 + H, bx1 + gap + step)
            if Lp > 0 and pins:
                xl = min(xs)
                pen.vdim(xl - dia / 2.0, z0 - Lp, bx0, z0, bx0 - gap)
                # pin pitch where the pins are seen: pin 1 to pin 2 along X
                p1 = next((p for p in pins if p["num"] == 1), None)
                p2 = next((p for p in pins if p["num"] == 2), None)
                if (st["pitch_dimension"] and p1 and p2
                        and abs(p2["centre"][0] - p1["centre"][0]) > dia):
                    pen.hdim(p1["centre"][0], bottom, p2["centre"][0], bottom, bottom - gap)
                    facts["pitch_mm"] = abs(p2["centre"][0] - p1["centre"][0]) / 1000.0
                    bottom -= step
            pen.hdim(bx0, z0, bx1, z0, bottom - gap)
        sb = lib.cell_bbox(view_name)
        pen.ctext(bcx, sb[1] - P(3.0) - lab_h / 2.0, "SIDE VIEW", lab_h)
    facts["warnings"] = warnings
    return facts


# --- main entry ----------------------------------------------------------------

def generate_package_drawing(session, save: bool = True, **overrides) -> dict:
    """Build (or rebuild) the package drawing. Any key of
    DEFAULT_PACKAGE_SETTINGS may be passed; the rest come from the saved
    settings. Returns {"cell", "package", "scale", "layout", "parts",
    "facts", "pin_functions_from", "warnings"}. One undo step."""
    from .api import SHEET_SIZES_MM
    from .assembly import STANDARD_SCALES, _group_size, _pick_scale, _scale_text

    lib = session.library
    unknown = set(overrides) - set(DEFAULT_PACKAGE_SETTINGS)
    if unknown:
        raise LayoutError(f"unknown package drawing setting(s): {', '.join(sorted(unknown))}")
    st = load_package_settings(lib)
    st.update(overrides)
    warnings = []

    design = st["design_cell"] or lib.top_cell_name
    pkg = st["package_cell"] or (find_package_cell(lib, design) if design in lib.cells else None)
    if not pkg or pkg not in lib.cells:
        raise LayoutError("no package found -- place a package cell with numbered pins "
                          "in the design, or pass package_cell=<name>")
    out = (st["cell_name"] or "PKGDWG").strip()
    if out in (pkg, design):
        raise LayoutError("the drawing cell can't be the package or design cell")
    base = "PKG" if out.upper() == "PKGDWG" else out
    names = {p: f"{base}_{p}" for p in _PART_NAMES}

    size = str(st["size"]).upper()
    if size not in SHEET_SIZES_MM:
        raise LayoutError(f"unknown size {size!r}; must be one of {sorted(SHEET_SIZES_MM)}")
    portrait = str(st["orientation"]).lower() == "portrait"
    short_mm, long_mm = SHEET_SIZES_MM[size]
    sheet_w = mm_to_dbu(short_mm if portrait else long_mm)
    sheet_h = mm_to_dbu(long_mm if portrait else short_mm)
    margin, gap = mm_to_dbu(st["margin_mm"]), mm_to_dbu(st["gap_mm"])
    area = (margin + gap, margin + mm_to_dbu(st["title_block_height_mm"]) + gap,
            sheet_w - margin - gap, sheet_h - margin - gap)

    layer = st["layer"]
    if layer is None:
        try:
            from ..io.techfile import load_topview_settings
            layer = int(load_topview_settings(lib).get("result_layer", -1))
        except Exception:
            layer = -1
    if layer is None or (isinstance(layer, int) and layer < 0):
        from ..core.layers import NUM_LAYERS
        for i in range(NUM_LAYERS):
            nm = (lib.layers[i].name or "").lower()
            if "document" in nm or "drawing" in nm:
                layer = i
                break
    if layer is None or (isinstance(layer, int) and layer < 0):
        raise LayoutError("no drawing layer -- pass layer=, set the Top View result layer, "
                          "or name a layer 'Drawing'")
    layer = lib.layers.resolve(layer)
    line_layer = lib.layers.resolve(st["line_layer"]) if st["line_layer"] is not None else layer

    pins = package_pins(lib, pkg)
    n_pins = max((p["num"] for p in pins), default=0)
    fns, fn_src = resolve_pin_functions(lib, st, n_pins)
    title = st["title"] or f"{pkg} PACKAGE OUTLINE"

    with session.batch():
        if out in lib.cells:
            lib.delete_cell(out)

        session.generate_drawing_sheet(
            names["SHEET"], layer, size=size,
            orientation="portrait" if portrait else "landscape",
            margin_mm=st["margin_mm"], title_block_height_mm=st["title_block_height_mm"],
            text_height_mm=st["title_text_mm"], line_width_mm=st["sheet_line_mm"],
            line_layer=line_layer, title=title,
            **{f: st[f] for f in ("dwg_no", "issue", "drawn_by", "drawn_date",
                                  "checked_by", "checked_date", "approved_by",
                                  "approved_date")})

        tables = []
        if st["pin_table"]:
            if n_pins < 1:
                warnings.append("pin table skipped: the package has no numbered pins")
            else:
                k = mm_to_dbu(st["table_text_mm"]) / _GEN_TEXT_DBU
                session.generate_pin_function_table(
                    names["PINTABLE"], layer, n_pins,
                    pins_per_group=_group_size(n_pins, st["pins_per_group"]),
                    functions=fns, row_height=_PIN_ROW * k,
                    col_widths=tuple(c * k for c in _PIN_COLS),
                    text_height=_GEN_TEXT_DBU * k, line_layer=line_layer,
                    line_width=mm_to_dbu(st["table_line_mm"]))
                tables.append(names["PINTABLE"])

        # paper size of the views is real*scale + paper: measure at 1:1 and
        # 2:1 and solve, so the scale pick is exact
        def paper(scale):
            _build_views(session, names["VIEW"], layer, line_layer, pkg, st, scale)
            x0, y0, x1, y1 = lib.cell_bbox(names["VIEW"])
            return x1 - x0, y1 - y0
        w1, h1 = paper(1.0)
        w2, h2 = paper(2.0)
        pw, ph = 2 * (w1 - w2), 2 * (h1 - h2)          # paper-size part, DBU on paper
        rw, rh = max(w1 - pw, 1.0), max(h1 - ph, 1.0)   # real part, DBU at 1:1

        n_notes = len([n for n in (st.get("notes") or []) if str(n).strip()]) + 1
        notes_h = mm_to_dbu(st["label_text_mm"]) * (1.6 * n_notes + 1.0)
        ax0, ay0, ax1, ay1 = area
        options = {}
        if tables:
            tw, th = (lambda b: (b[2] - b[0], b[3] - b[1]))(lib.cell_bbox(tables[0]))
            if tw + gap < ax1 - ax0 and th <= ay1 - ay0:
                options["side"] = (ax0, ay0, ax1 - tw - gap, ay1)
            if tw <= ax1 - ax0 and th + gap < ay1 - ay0:
                options["bottom"] = (ax0, ay0 + th + gap, ax1, ay1)
        else:
            options["side"] = area
        want = str(st["layout"]).lower()
        if want in ("side", "bottom"):
            if want not in options:
                raise LayoutError(f"the pin table doesn't fit in a {want} layout on "
                                  f"{size} {st['orientation']}")
            options = {want: options[want]}
        if not options:
            raise LayoutError(f"the pin table doesn't fit on {size} {st['orientation']}")

        def fit(region):
            fw = (region[2] - region[0] - pw) / rw
            fh = (region[3] - region[1] - notes_h - ph) / rh
            return min(fw, fh)

        layout = max(options, key=lambda o: (fit(options[o]), o == "side"))
        region = options[layout]
        if st["scale"]:
            scale = float(st["scale"])
            if scale > fit(region) * 1.0001:
                warnings.append(f"scale {_scale_text(scale)} overflows the drawing area")
        else:
            f = fit(region)
            if f < STANDARD_SCALES[-1]:
                raise LayoutError(f"the package doesn't fit on {size} {st['orientation']} -- "
                                  "try a larger sheet or smaller dimension text")
            scale = _pick_scale(f)
        facts = _build_views(session, names["VIEW"], layer, line_layer, pkg, st, scale)
        warnings.extend(facts.pop("warnings"))
        vx0, vy0, vx1, vy1 = lib.cell_bbox(names["VIEW"])

        lib.new_cell(out)
        session.current_cell_name = out
        session.sref(names["SHEET"], (0, 0))
        rx0, ry0, rx1, ry1 = region
        cx = (rx0 + rx1) / 2.0
        cy = (ry0 + notes_h + ry1) / 2.0
        vcx, vcy = (vx0 + vx1) / 2.0, (vy0 + vy1) / 2.0
        session.sref(names["VIEW"], (round(cx - vcx * scale), round(cy - vcy * scale)),
                     magnification=scale)

        th_ = mm_to_dbu(st["label_text_mm"])
        lines = [f"SCALE {_scale_text(scale)}"] + [str(n) for n in (st.get("notes") or [])
                                                     if str(n).strip()]
        y = cy - (vcy - vy0) * scale - th_ * 2.0
        for t in lines:
            session.text(layer, (round(cx - len(t) * th_ * 0.3), round(y)), t, height=round(th_))
            y -= th_ * 1.6

        if tables:
            bx0, by0, bx1, by1 = lib.cell_bbox(tables[0])
            if layout == "side":
                session.sref(tables[0], (round(ax1 - bx1), round(ay1 - by1)))
            else:
                session.sref(tables[0], (round((ax0 + ax1) / 2.0 - (bx0 + bx1) / 2.0),
                                         round(ay0 - by0)))

        if save:
            keep = {k: v for k, v in st.items() if k in overrides}
            save_package_settings(lib, keep)
            if "pin_functions" in overrides and overrides["pin_functions"]:
                try:
                    from .assembly import load_assembly_settings, save_assembly_settings
                    a = load_assembly_settings(lib)
                    a["pin_functions"] = {str(p): v for p, v in overrides["pin_functions"].items()}
                    save_assembly_settings(lib, a, remember=False)
                except Exception:
                    pass

    if fn_src == "none" and st["pin_table"]:
        warnings.append("pin functions blank: none saved and none found in the netlist")
    return {"cell": out, "package": pkg, "scale": scale, "layout": layout,
            "parts": {p.lower(): n for p, n in names.items() if n in lib.cells},
            "facts": facts, "pin_functions_from": fn_src, "warnings": warnings}

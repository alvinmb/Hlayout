# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read-only reader for KiCad 6+ schematics (.kicad_sch).

load(path) -> Schematic: the embedded library symbols (graphics and pins),
the placed symbols with their fields, wires, buses, junctions, no-connect
marks, labels, free text and hierarchical sheet boxes. Child sheets are
read too (Schematic.children, keyed by the sheet's file name).

Coordinates stay in schematic millimetres, y down, as KiCad stores the
sheet. Library symbol coordinates are y up; Symbol.to_sheet() maps a
symbol-space point onto the sheet (mirror, then rotate counter-clockwise,
then flip y -- the convention kicad_backannotate uses for the pins).

Used by the Schematic Placement window (gui/schematic_window.py); nothing
here writes the schematic.
"""

import math
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# --- S-expressions -----------------------------------------------------------------

class Sym(str):
    """A bare (unquoted) S-expression atom, as opposed to a quoted string."""


def parse_sexpr(text: str):
    """The S-expression in ``text`` as nested lists: bare atoms are Sym,
    quoted strings are str (escapes undone)."""
    stack: List[list] = [[]]
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "(":
            stack.append([])
            i += 1
        elif ch == ")":
            if len(stack) < 2:
                raise ValueError("unbalanced S-expression")
            done = stack.pop()
            stack[-1].append(done)
            i += 1
        elif ch == '"':
            j = i + 1
            buf = []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    buf.append({"n": "\n", "t": "\t"}.get(nxt, nxt))
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            stack[-1].append("".join(buf))
            i = j + 1
        elif ch.isspace():
            i += 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"':
                j += 1
            stack[-1].append(Sym(text[i:j]))
            i = j
    if len(stack) != 1:
        raise ValueError("unbalanced S-expression")
    return stack[0][0] if len(stack[0]) == 1 else stack[0]


def _head(e) -> str:
    return e[0] if isinstance(e, list) and e and isinstance(e[0], Sym) else ""


def _kids(e, head: str) -> list:
    return [k for k in e[1:] if _head(k) == head] if isinstance(e, list) else []


def _kid(e, head: str):
    for k in (e[1:] if isinstance(e, list) else ()):
        if _head(k) == head:
            return k
    return None


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _at(e) -> Tuple[float, float, float]:
    a = _kid(e, "at")
    if a is None:
        return (0.0, 0.0, 0.0)
    return (_num(a[1] if len(a) > 1 else 0), _num(a[2] if len(a) > 2 else 0),
            _num(a[3] if len(a) > 3 else 0))


def _yes(e, head: str, default: bool) -> bool:
    k = _kid(e, head)
    if k is None:
        return default
    return len(k) < 2 or str(k[1]).lower() in ("yes", "true")


def _hidden(e) -> bool:
    """A (hide yes) / bare hide in the item or its effects."""
    for scope in (e, _kid(e, "effects")):
        if not isinstance(scope, list):
            continue
        for k in scope[1:]:
            if isinstance(k, Sym) and k == "hide":
                return True
            if _head(k) == "hide":
                return len(k) < 2 or str(k[1]).lower() in ("yes", "true")
    return False


def _font_size(e) -> float:
    eff = _kid(e, "effects")
    font = _kid(eff, "font") if eff is not None else None
    size = _kid(font, "size") if font is not None else None
    return _num(size[1], 1.27) if size is not None and len(size) > 1 else 1.27


def _justify(e) -> Tuple[str, ...]:
    eff = _kid(e, "effects")
    j = _kid(eff, "justify") if eff is not None else None
    return tuple(str(x) for x in j[1:]) if j is not None else ()


def _pts(e) -> List[Tuple[float, float]]:
    p = _kid(e, "pts")
    return [(_num(xy[1]), _num(xy[2])) for xy in _kids(p, "xy")] if p is not None else []


def _fill(e) -> str:
    f = _kid(e, "fill")
    t = _kid(f, "type") if f is not None else None
    return str(t[1]) if t is not None and len(t) > 1 else "none"


def _stroke_width(e) -> float:
    s = _kid(e, "stroke")
    w = _kid(s, "width") if s is not None else None
    return _num(w[1]) if w is not None and len(w) > 1 else 0.0


# --- model ---------------------------------------------------------------------------

@dataclass
class Graphic:
    """One drawing item of a library symbol, symbol coordinates (y up).
    kind: polyline (pts), rectangle (pts = two corners), circle (pts =
    [centre], radius), arc (pts = start, mid, end), bezier (pts), text."""
    kind: str
    pts: List[Tuple[float, float]]
    radius: float = 0.0
    fill: str = "none"
    width: float = 0.0
    text: str = ""
    size: float = 1.27
    angle: float = 0.0


@dataclass
class Pin:
    number: str
    name: str
    x: float
    y: float
    angle: float
    length: float
    hidden: bool = False


@dataclass
class LibSymbol:
    lib_id: str
    graphics: Dict[Tuple[int, int], List[Graphic]] = field(default_factory=dict)
    pins: Dict[Tuple[int, int], List[Pin]] = field(default_factory=dict)
    pin_names_hidden: bool = False
    pin_numbers_hidden: bool = False
    pin_name_offset: float = 0.508
    power: bool = False

    def items(self, unit: int, style: int = 1):
        """(graphics, pins) drawn for one unit / body style: those of
        unit 0 (common) and of ``unit``; style 0 (common) and ``style``."""
        g, p = [], []
        for (u, s), lst in self.graphics.items():
            if u in (0, unit) and s in (0, style):
                g.extend(lst)
        for (u, s), lst in self.pins.items():
            if u in (0, unit) and s in (0, style):
                p.extend(lst)
        return g, p


@dataclass
class Field:
    name: str
    text: str
    x: float
    y: float
    angle: float = 0.0
    size: float = 1.27
    justify: Tuple[str, ...] = ()
    hidden: bool = False


@dataclass
class Symbol:
    lib_id: str
    ref: str
    value: str
    footprint: str
    x: float
    y: float
    rot: float = 0.0
    mirror: Optional[str] = None
    unit: int = 1
    style: int = 1
    dnp: bool = False
    on_board: bool = True
    in_bom: bool = True
    fields: List[Field] = field(default_factory=list)
    uuid: str = ""

    def to_sheet(self, x: float, y: float) -> Tuple[float, float]:
        """A symbol-space point (y up) on the sheet (y down)."""
        if self.mirror == "x":
            y = -y
        elif self.mirror == "y":
            x = -x
        th = math.radians(self.rot)
        c, s = math.cos(th), math.sin(th)
        rx, ry = x * c - y * s, x * s + y * c
        return (self.x + rx, self.y - ry)

    @property
    def is_power(self) -> bool:
        return self.ref.startswith("#")


@dataclass
class Label:
    kind: str           # label | global_label | hierarchical_label | text
    text: str
    x: float
    y: float
    angle: float = 0.0
    size: float = 1.27
    shape: str = ""
    justify: Tuple[str, ...] = ()


@dataclass
class SheetBox:
    name: str
    file: str
    x: float
    y: float
    w: float
    h: float
    pins: List[Label] = field(default_factory=list)


@dataclass
class Schematic:
    path: str = ""
    title: str = ""
    lib_symbols: Dict[str, LibSymbol] = field(default_factory=dict)
    symbols: List[Symbol] = field(default_factory=list)
    wires: List[Tuple[float, float, float, float]] = field(default_factory=list)
    buses: List[Tuple[float, float, float, float]] = field(default_factory=list)
    lines: List[List[Tuple[float, float]]] = field(default_factory=list)
    junctions: List[Tuple[float, float]] = field(default_factory=list)
    no_connects: List[Tuple[float, float]] = field(default_factory=list)
    labels: List[Label] = field(default_factory=list)
    sheets: List[SheetBox] = field(default_factory=list)
    children: Dict[str, "Schematic"] = field(default_factory=dict)

    # --- queries -------------------------------------------------------------
    def all_sheets(self) -> List[Tuple[str, "Schematic"]]:
        """[(name, schematic)] -- this sheet ("Root") then every child,
        depth first, each once."""
        out, seen = [("Root", self)], {os.path.normcase(os.path.abspath(self.path or "."))}

        def walk(sch):
            for sb in sch.sheets:
                ch = sch.children.get(sb.file)
                if ch is None:
                    continue
                key = os.path.normcase(os.path.abspath(ch.path or sb.file))
                if key in seen:
                    continue
                seen.add(key)
                out.append((sb.name or sb.file, ch))
                walk(ch)
        walk(self)
        return out

    def find(self, ref: str) -> Optional[Tuple["Schematic", Symbol]]:
        for _name, sch in self.all_sheets():
            for s in sch.symbols:
                if s.ref == ref:
                    return sch, s
        return None

    def symbol_items(self, sym: Symbol):
        lib = self.lib_symbols.get(sym.lib_id)
        if lib is None:
            return [], []
        return lib.items(sym.unit, sym.style)

    def pin_ends(self, sym: Symbol) -> Dict[str, Tuple[float, float]]:
        """{pin number: sheet point} -- where wires connect."""
        _g, pins = self.symbol_items(sym)
        return {p.number: sym.to_sheet(p.x, p.y) for p in pins}

    def symbol_bbox(self, sym: Symbol) -> Tuple[float, float, float, float]:
        """Sheet box round the symbol's body and pins (not its fields)."""
        g, pins = self.symbol_items(sym)
        xs, ys = [], []

        def add(px, py):
            X, Y = sym.to_sheet(px, py)
            xs.append(X)
            ys.append(Y)
        for it in g:
            if it.kind == "circle" and it.pts:
                cx, cy = it.pts[0]
                for dx, dy in ((-1, -1), (1, 1), (-1, 1), (1, -1)):
                    add(cx + dx * it.radius, cy + dy * it.radius)
            elif it.kind != "text":
                for p in it.pts:
                    add(*p)
        for p in pins:
            add(p.x, p.y)
            a = math.radians(p.angle)
            add(p.x + p.length * math.cos(a), p.y + p.length * math.sin(a))
        if not xs:
            return (sym.x - 1.27, sym.y - 1.27, sym.x + 1.27, sym.y + 1.27)
        return (min(xs), min(ys), max(xs), max(ys))

    def extent(self) -> Tuple[float, float, float, float]:
        xs, ys = [], []
        for s in self.symbols:
            b = self.symbol_bbox(s)
            xs += [b[0], b[2]]
            ys += [b[1], b[3]]
        for w in self.wires + self.buses:
            xs += [w[0], w[2]]
            ys += [w[1], w[3]]
        for lb in self.labels:
            xs.append(lb.x)
            ys.append(lb.y)
        for sb in self.sheets:
            xs += [sb.x, sb.x + sb.w]
            ys += [sb.y, sb.y + sb.h]
        if not xs:
            return (0.0, 0.0, 297.0, 210.0)
        return (min(xs), min(ys), max(xs), max(ys))


# --- reading -------------------------------------------------------------------------

def _graphic(e) -> Optional[Graphic]:
    h = _head(e)
    if h in ("polyline", "bezier"):
        return Graphic(h, _pts(e), fill=_fill(e), width=_stroke_width(e))
    if h == "rectangle":
        a, b = _kid(e, "start"), _kid(e, "end")
        if a is None or b is None:
            return None
        return Graphic("rectangle", [(_num(a[1]), _num(a[2])), (_num(b[1]), _num(b[2]))],
                       fill=_fill(e), width=_stroke_width(e))
    if h == "circle":
        c, r = _kid(e, "center"), _kid(e, "radius")
        if c is None or r is None:
            return None
        return Graphic("circle", [(_num(c[1]), _num(c[2]))], radius=_num(r[1]),
                       fill=_fill(e), width=_stroke_width(e))
    if h == "arc":
        s, m, en = _kid(e, "start"), _kid(e, "mid"), _kid(e, "end")
        if s is None or en is None:
            return None
        pts = [(_num(s[1]), _num(s[2]))]
        if m is not None:
            pts.append((_num(m[1]), _num(m[2])))
        pts.append((_num(en[1]), _num(en[2])))
        return Graphic("arc", pts, fill=_fill(e), width=_stroke_width(e))
    if h == "text" and len(e) > 1 and isinstance(e[1], str):
        x, y, ang = _at(e)
        return Graphic("text", [(x, y)], text=str(e[1]), size=_font_size(e), angle=ang / 10.0
                       if abs(ang) > 360 else ang)
    return None


def _unit_style(name: str) -> Tuple[int, int]:
    """'2N2219_1_1' -> (1, 1)."""
    parts = name.rsplit("_", 2)
    try:
        return int(parts[-2]), int(parts[-1])
    except (ValueError, IndexError):
        return (0, 0)


def _lib_symbol(e) -> LibSymbol:
    ls = LibSymbol(str(e[1]))
    pn = _kid(e, "pin_names")
    if pn is not None:
        ls.pin_names_hidden = _hidden(pn)
        off = _kid(pn, "offset")
        if off is not None and len(off) > 1:
            ls.pin_name_offset = _num(off[1], 0.508)
    pnum = _kid(e, "pin_numbers")
    if pnum is not None:
        ls.pin_numbers_hidden = _hidden(pnum)
    ls.power = _kid(e, "power") is not None

    def take(blk, key):
        for k in blk[1:]:
            h = _head(k)
            if h == "pin":
                x, y, ang = _at(k)
                ln = _kid(k, "length")
                nm = _kid(k, "name")
                nu = _kid(k, "number")
                ls.pins.setdefault(key, []).append(Pin(
                    number=str(nu[1]) if nu is not None and len(nu) > 1 else "",
                    name=str(nm[1]) if nm is not None and len(nm) > 1 else "",
                    x=x, y=y, angle=ang, length=_num(ln[1]) if ln is not None else 0.0,
                    hidden=_hidden(k)))
            else:
                g = _graphic(k)
                if g is not None:
                    ls.graphics.setdefault(key, []).append(g)
    take(e, (0, 0))
    for sub in _kids(e, "symbol"):
        take(sub, _unit_style(str(sub[1])))
    return ls


def _instance_ref(e) -> Optional[str]:
    inst = _kid(e, "instances")
    if inst is None:
        return None
    for proj in _kids(inst, "project"):
        for path in _kids(proj, "path"):
            r = _kid(path, "reference")
            if r is not None and len(r) > 1:
                return str(r[1])
    return None


def _symbol(e) -> Symbol:
    lib_id = _kid(e, "lib_id")
    x, y, rot = _at(e)
    mir = _kid(e, "mirror")
    unit = _kid(e, "unit")
    style = _kid(e, "body_style") or _kid(e, "convert")
    props = {}
    fields = []
    for p in _kids(e, "property"):
        if len(p) < 3:
            continue
        name, text = str(p[1]), str(p[2])
        props[name] = text
        fx, fy, fa = _at(p)
        fields.append(Field(name, text, fx, fy, fa, _font_size(p), _justify(p), _hidden(p)))
    ref = props.get("Reference", "")
    inst = _instance_ref(e)
    if inst and (not ref or ref.endswith("?")):
        ref = inst
        for f in fields:
            if f.name == "Reference":
                f.text = inst
    uu = _kid(e, "uuid")
    return Symbol(
        lib_id=str(lib_id[1]) if lib_id is not None else "", ref=ref,
        value=props.get("Value", ""), footprint=props.get("Footprint", ""),
        x=x, y=y, rot=rot, mirror=str(mir[1]) if mir is not None and len(mir) > 1 else None,
        unit=int(_num(unit[1], 1)) if unit is not None else 1,
        style=int(_num(style[1], 1)) if style is not None else 1,
        dnp=_yes(e, "dnp", False), on_board=_yes(e, "on_board", True),
        in_bom=_yes(e, "in_bom", True), fields=fields,
        uuid=str(uu[1]) if uu is not None and len(uu) > 1 else "")


def _label(e, kind) -> Label:
    x, y, ang = _at(e)
    shp = _kid(e, "shape")
    return Label(kind, str(e[1]) if len(e) > 1 else "", x, y, ang, _font_size(e),
                 str(shp[1]) if shp is not None and len(shp) > 1 else "", _justify(e))


def parse(text: str, path: str = "") -> Schematic:
    root = parse_sexpr(text)
    if _head(root) != "kicad_sch":
        raise ValueError(f"{path or 'text'}: not a KiCad schematic")
    sch = Schematic(path=path)
    tb = _kid(root, "title_block")
    if tb is not None:
        t = _kid(tb, "title")
        if t is not None and len(t) > 1:
            sch.title = str(t[1])
    ls = _kid(root, "lib_symbols")
    if ls is not None:
        for e in _kids(ls, "symbol"):
            sym = _lib_symbol(e)
            sch.lib_symbols[sym.lib_id] = sym
    for e in root[1:]:
        h = _head(e)
        if h == "symbol":
            sch.symbols.append(_symbol(e))
        elif h in ("wire", "bus"):
            p = _pts(e)
            for a, b in zip(p, p[1:]):
                (sch.wires if h == "wire" else sch.buses).append((a[0], a[1], b[0], b[1]))
        elif h == "polyline":
            sch.lines.append(_pts(e))
        elif h == "junction":
            x, y, _ = _at(e)
            sch.junctions.append((x, y))
        elif h == "no_connect":
            x, y, _ = _at(e)
            sch.no_connects.append((x, y))
        elif h in ("label", "global_label", "hierarchical_label", "text"):
            sch.labels.append(_label(e, h))
        elif h == "sheet":
            x, y, _ = _at(e)
            sz = _kid(e, "size")
            props = {str(p[1]): str(p[2]) for p in _kids(e, "property") if len(p) > 2}
            sb = SheetBox(props.get("Sheetname", props.get("Sheet name", "")),
                          props.get("Sheetfile", props.get("Sheet file", "")),
                          x, y, _num(sz[1]) if sz is not None else 0.0,
                          _num(sz[2]) if sz is not None else 0.0)
            for pin in _kids(e, "pin"):
                sb.pins.append(_label(pin, "sheet_pin"))
            sch.sheets.append(sb)
    return sch


def load(path: str, _seen=None) -> Schematic:
    """Read ``path`` and every child sheet it uses (each file once)."""
    path = os.path.abspath(path)
    seen = _seen if _seen is not None else set()
    seen.add(os.path.normcase(path))
    with open(path, "r", encoding="utf-8") as f:
        sch = parse(f.read(), path)
    base = os.path.dirname(path)
    for sb in sch.sheets:
        if not sb.file:
            continue
        child = os.path.join(base, sb.file)
        key = os.path.normcase(os.path.abspath(child))
        if key in seen or not os.path.isfile(child):
            continue
        try:
            sch.children[sb.file] = load(child, seen)
        except (OSError, ValueError):
            pass
    return sch


def schematic_for_netlist(netlist_path: str) -> Optional[str]:
    """The .kicad_sch beside a netlist (same base name), or None."""
    if not netlist_path:
        return None
    p = os.path.splitext(netlist_path)[0] + ".kicad_sch"
    return p if os.path.isfile(p) else None


def arc_points(p0, pm, p1, n: int = 16) -> List[Tuple[float, float]]:
    """Points along the circular arc start -> mid -> end (any frame)."""
    (ax, ay), (bx, by), (cx, cy) = p0, pm, p1
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [p0, p1]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay)
          + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx)
          + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    t0 = math.atan2(ay - uy, ax - ux)
    tm = math.atan2(by - uy, bx - ux)
    t1 = math.atan2(cy - uy, cx - ux)

    def norm(a):
        while a < 0:
            a += 2 * math.pi
        return a
    span = norm(t1 - t0)
    if norm(tm - t0) > span:          # the mid point says go the other way
        span -= 2 * math.pi
    return [(ux + r * math.cos(t0 + span * i / n), uy + r * math.sin(t0 + span * i / n))
            for i in range(n + 1)]

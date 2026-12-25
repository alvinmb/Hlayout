# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Nets: shorts, net tracing and highlight, design net names, netlist
import, extraction and export.

Part of hlayout.scripting.api.Session (a mixin): these methods are
Session's own -- call them on a Session as always."""

from typing import List, Optional

from ..core.errors import LayoutError
from ..io.techfile import (
    dielectric_layer_number,
    load_bond_rules,
    load_netlist_settings,
    load_route_rules,
)


class NetsMixin:
    def audit_routing(self, cell_name: Optional[str] = None, max_die_bond: float = 2000.0,
                      part_margin: float = 0.0, bond_over_copper: bool = False) -> list:
        """The routing audit -- chip-and-wire faults the width / space /
        bond-length DRC rules don't see: BOND OVER PART (a die bond or
        jumper over a part's body or terminations, or another die),
        LONG DIE BOND (over ``max_die_bond`` um) and
        DEAD END (a track end on nothing). Returns [{"kind", "message",
        "at", "box"}] (scripting.route_audit). Tracks may run under die
        bonds; ``bond_over_copper=True`` lists those too, for a process
        that doesn't allow it."""
        from .route_audit import audit
        return audit(self, cell_name=cell_name, max_die_bond=max_die_bond,
                     part_margin=part_margin, bond_over_copper=bond_over_copper)

    def find_shorts(self, cell_name: Optional[str] = None) -> list:
        """Short circuits: copper that joins pads of two or more design
        nets (net names, see import_net_names()). Spacing DRC can't see
        these -- touching copper of two nets is one shape to it. Returns
        [{"nets": [names], "pins": {net: [pads]}, "at": [(x, y)]}] -- ``at``
        the via windows / crossings where the nets' copper meets, ``where``
        [{"at", "nets", "how"}] what meets there (see
        NetTracer.meeting_points)."""
        from ..io.techfile import load_net_names
        names = load_net_names(self.library)
        if not names:
            return []
        name = cell_name or self.current_cell_name
        tr = self.net_tracer(cell_name=name)
        groups = {}
        for p, n in names.items():
            if p in tr.pin_node:
                groups.setdefault(tr.dsu.find(tr.pin_node[p]), {}).setdefault(n, []).append(p)
        out = []
        for root, by_net in groups.items():
            if len(by_net) < 2:
                continue
            # where do the nets meet? each grows out from its own pads,
            # drawn shape by drawn shape (see NetTracer.meeting_points)
            try:
                meet = tr.meeting_points(by_net)
            except Exception:
                meet = []
            out.append({"nets": sorted(by_net), "pins": {n: sorted(v) for n, v in by_net.items()},
                        "at": [m["at"] for m in meet], "where": meet})
        return out

    def net_tracer(self, layers=None, cell_name: Optional[str] = None):
        """A hlayout.core.nettrace.NetTracer for ``cell_name`` (default:
        the current cell) over ``layers`` -- default: Setup > Route
        Layers' two conductors (layer_a/layer_b), falling back to the
        Tools > Extract Netlist... conductor selection -- with the
        dielectric fill from Setup > Dielectric Fill Rules... deciding
        where the two layers actually connect (via windows only)."""
        from ..core.nettrace import NetTracer
        name = cell_name or self.current_cell_name
        if name is None:
            raise LayoutError("no current cell; call new_cell()/use_cell() first")
        resolve = self.library.layers.resolve
        if layers is None:
            rr = load_route_rules(self.library)
            layers = [l for l in (rr.get("layer_a"), rr.get("layer_b"))
                      if isinstance(l, int) and l >= 0]
            if not layers:
                layers = list(load_netlist_settings(self.library).get("conductor_layers") or [])
        layers = [resolve(l) for l in layers]
        if not layers:
            raise LayoutError("no conductor layers -- pass layers=... or set Setup > Route Layers...")
        diel = dielectric_layer_number(self.library)
        if diel in layers:
            diel = -1
        cell = self.library.get_cell(name)
        # One tracer per design state: the shorts check, the SLI and the
        # tools that follow an edit all ask for the same one. It is keyed
        # on the full content of the cell and everything under it plus the
        # technology (core.fingerprint), so any change builds a new one;
        # the tracer keeps no reference to the design, only what it worked out.
        from ..core.fingerprint import design_fingerprint
        key = (name, tuple(layers), diel, self.DIELECTRIC_FILL_DATATYPE,
               design_fingerprint(self.library, name))
        cache = self.__dict__.setdefault("_tracer_cache", {})
        tr = cache.get(key)
        if tr is not None:
            cache[key] = cache.pop(key)          # most recently used last
            return tr
        pins, links = self._bond_pins(cell, links=True)
        tr = NetTracer(self.library, cell, layers,
                       dielectric_layer=diel if diel >= 0 else None,
                       fill_datatype=self.DIELECTRIC_FILL_DATATYPE,
                       extra_pins=pins, extra_links=links)
        cache[key] = tr
        while len(cache) > self.TRACER_CACHE_SIZE:
            cache.pop(next(iter(cache)))
        return tr

    #: net tracers kept (by design state) -- see net_tracer()
    TRACER_CACHE_SIZE = 4

    def _wire_layers(self) -> list:
        """The layers wire bonds are drawn on: the Wire Bonds tab's (chip
        bonds) and a layer named for header / package bonds (where Bond
        Header Pins draws)."""
        from ..io.techfile import load_bond_rules
        out = []
        try:
            b = int(load_bond_rules(self.library).get("layer", -1))
            if b >= 0:
                out.append(b)
        except Exception:
            pass
        try:
            from .iopads import _header_bond_layer
            h = int(_header_bond_layer(self))
            if h >= 0 and h not in out:
                out.append(h)
        except Exception:
            pass
        return out

    def _bond_pins(self, cell, tol: float = 2.0, links: bool = False):
        """[((x, y), "REF.PIN")]: for each wire bond (chip or header bond)
        with one end on a placed part's pad on the isolated pad layers (a
        bare die, a header pin), its other end -- where that pin's net
        reaches the substrate copper (its bond finger, its I/O pad).
        ``links=True``: (pins, jumpers), jumpers [((x, y), (x, y))] the two
        ends of each bond with no pad at either end (a wire-bond jumper
        between two lands -- the copper at its ends is one net)."""
        from ..core.shapes import Path as _P
        from ..io.techfile import load_bond_rules
        from .fanout import _xf, die_pads
        empty = ([], []) if links else []
        try:
            br = load_bond_rules(self.library)
        except Exception:
            return empty
        wl = set(self._wire_layers())
        pad_layers = [int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0]
        if not wl:
            return empty
        pads, boxes = [], []
        for r in cell.srefs:
            if r.label:
                f = _xf(r)
                dp = die_pads(self.library, r.cell_name, pad_layers) if pad_layers else {}
                pads += [(f(v), f"{r.label}.{p}") for p, v in dp.items()]
                if dp:
                    try:
                        bb = self.library.cell_bbox(r.cell_name)
                        cs = [f((bb[0], bb[1])), f((bb[2], bb[3]))]
                        boxes.append((min(c[0] for c in cs), min(c[1] for c in cs),
                                      max(c[0] for c in cs), max(c[1] for c in cs)))
                    except Exception:
                        pass

        def on_part(p):
            return any(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for x0, y0, x1, y1 in boxes)

        def owner(p):
            for w, name in pads:
                if abs(p[0] - w[0]) <= tol and abs(p[1] - w[1]) <= tol:
                    return name
            return None
        out, jumpers = [], []
        for sh in cell.shapes:
            if isinstance(sh, _P) and sh.layer in wl and len(sh.points) == 2:
                a, b = tuple(sh.points[0]), tuple(sh.points[1])
                oa, ob = owner(a), owner(b)
                if oa and not ob:
                    out.append((b, oa))
                elif ob and not oa:
                    out.append((a, ob))
                elif not oa and not ob and pad_layers and not on_part(a) and not on_part(b):
                    # a jumper between two lands -- not a die bond knocked
                    # off its pad (its end over the part would join the
                    # die's attach pad to the finger)
                    jumpers.append((a, b))
        return (out, jumpers) if links else out

    def highlight_net(self, target, layers=None, cell_name: Optional[str] = None,
                      prefer_layer=None, tol: float = 0.0, notify: bool = True):
        """Trace the net of ``target`` -- an (x, y) DBU point on a pad or
        trace, a pad name "RefDes.Pin" (a pad drawn directly in the cell
        is "IO.<pin>"), or a design net name (see set_net_names() /
        import_net_names(); every routed fragment of that net is
        highlighted, joined or not; a point or pad on a named net shows the
        whole net the same way) -- and make it the current highlight
        (``self.net_highlight``; the GUI draws every piece of copper and
        every pad on it). Returns the hlayout.core.nettrace.NetTrace,
        with ``.name`` the design net name ("unnamed" if none is known,
        "A + B (SHORT)" if pads of two named nets are connected),
        ``.fragments`` the number of separate copper groups and
        ``.missing`` the named net's pads not on this copper. Raises
        LayoutError if there's no pad/track there or no such pad or net.
        ``tol`` (DBU) lets a click just beside a pad or thin track still
        pick it (the nearest piece within ``tol`` wins).
        Highlighting never edits the design. See clear_net_highlight()."""
        from ..io.techfile import load_net_names
        tracer = self.net_tracer(layers=layers, cell_name=cell_name)
        names = load_net_names(self.library)
        tr = None
        if isinstance(target, str):
            key = target.strip()
            tr = tracer.trace_pin(key)
            if tr is None:
                tr = tracer.trace_net_name(key, names)
            if tr is None:
                raise LayoutError(f"There is no pad or net called {key!r}. Use a pad name "
                                  f"like U1.5 (I/O pads are IO.<pin>) or a net name.")
        else:
            x, y = target
            tr = tracer.trace_point(x, y, prefer_layer=prefer_layer, tol=tol)
            if tr is None:
                lay = " or ".join(f"{n} ({self.library.layers[n].name})" for n in tracer.layers)
                raise LayoutError(f"Nothing to highlight at ({x / 1000:.3f}, {y / 1000:.3f}) mm: "
                                  f"click on a pad or track on layer {lay}.")
        # A click (or a pad name) traces the copper joined to that spot;
        # when its pads all carry one design net name, show EVERY piece
        # of that net -- the fragments not yet joined to this one too.
        # ``missing`` stays what isn't joined to the piece picked.
        tr.name_from(names)
        missing = tr.missing_pads(names)
        nets = {names[p].upper(): names[p] for p in tr.pins if p in names}
        if len(nets) == 1:
            full = tracer.trace_net_name(next(iter(nets.values())), names)
            if full is not None and len(full.pieces) > len(tr.pieces):
                full.seed = tr.seed
                tr = full
                tr.name_from(names)
        tr.fragments = len({tracer.dsu.find(tracer.pin_node[p]) for p in tr.pins
                            if p in tracer.pin_node}) or 1
        tr.missing = missing
        tr.cell_name = cell_name or self.current_cell_name
        tr.pad_boxes = [tracer.pin_box(p) for p in tr.pins if tracer.pin_box(p)]
        tr.trace_layers = layers
        self.net_highlight = tr
        if notify:
            self._notify()
        return tr

    def retrace_net_highlight(self):
        """Trace the highlighted net again on the design as it is now -- a
        part moved, a track added -- so the highlight follows the copper
        and pads it shows: by its design net name when it has one, else by
        one of its pads (which moves with its part). Keeps the old
        highlight if the net is gone. Returns the current highlight."""
        tr = getattr(self, "net_highlight", None)
        if tr is None:
            return None
        name = tr.name
        if len(tr.net_names) == 1:
            target = name
        elif tr.pins:
            target = tr.pins[0]
        else:
            return tr
        try:
            return self.highlight_net(target, layers=getattr(tr, "trace_layers", None),
                                      cell_name=getattr(tr, "cell_name", None), notify=False)
        except Exception:
            return tr

    def set_net_names(self, pad_nets: dict, replace: bool = True) -> int:
        """Store the design's intended netlist as {"RefDes.Pin": net}
        (module I/O pads are "IO.<pin>") -- what Highlight Net names a
        traced net by. ``replace=False`` merges into the existing map.
        Returns the number of named pads."""
        from ..io.techfile import load_net_names, save_net_names
        cur = {} if replace else load_net_names(self.library)
        cur.update({str(k): str(v) for k, v in pad_nets.items()})
        save_net_names(self.library, cur)
        return len(cur)

    def read_netlist(self, path: str, resistors: bool = True) -> dict:
        """Step 1 of the design flow: read the design's netlist (KiCad .net,
        CSV or Tango) -- every pad's net name stored, and every printed
        resistor put in the Resistor Designer's list to be designed before
        Auto Place lays the parts out. See
        hlayout.scripting.netlist_flow.read_design_netlist()."""
        from .netlist_flow import read_design_netlist
        return read_design_netlist(self, path, resistors=resistors)

    def import_net_names(self, path: str, replace: bool = True) -> int:
        """Read pad -> net names from a CSV with a header row: either a
        ``pad`` column ("U1.5") or ``ref``/``refdes`` + ``pin`` columns,
        plus a ``net`` (or ``net_name``/``signal``) column. Column names
        are case-insensitive. Returns the number of named pads stored
        (see set_net_names())."""
        import csv
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            raise LayoutError(f"{path}: no rows")
        cols = {c.lower().strip(): c for c in rows[0].keys() if c}
        net_c = next((cols[k] for k in ("net", "net_name", "netname", "signal") if k in cols), None)
        pad_c = next((cols[k] for k in ("pad", "refdes.pin", "pin_name") if k in cols), None)
        ref_c = next((cols[k] for k in ("ref", "refdes", "ref_des", "designator") if k in cols), None)
        pin_c = next((cols[k] for k in ("pin", "pin_number", "pad_number") if k in cols), None)
        if net_c is None or (pad_c is None and not (ref_c and pin_c)):
            raise LayoutError(f"{path}: need a 'net' column and 'pad' or 'ref'+'pin' columns "
                              f"(found {sorted(cols)})")
        out = {}
        for r in rows:
            net = (r.get(net_c) or "").strip()
            pad = (r.get(pad_c) or "").strip() if pad_c else \
                f"{(r.get(ref_c) or '').strip()}.{(r.get(pin_c) or '').strip()}"
            if net and pad and not pad.startswith(".") and not pad.endswith("."):
                out[pad] = net
        return self.set_net_names(out, replace=replace)

    def clear_net_highlight(self) -> None:
        """Remove the Highlight Net overlay."""
        if getattr(self, "net_highlight", None) is not None:
            self.net_highlight = None
            self._notify()

    def check_schematic(self, path: Optional[str] = None,
                        cell_name: Optional[str] = None) -> list:
        """The schematic is the single source of truth: compare the layout
        with the schematic's netlist (``path``, default the one Read Netlist
        last read) and return every difference -- [{"kind", "message",
        "at", "box"}], kinds PART MISSING, EXTRA PART, SHORT, OPEN, WRONG
        NET NAME, HEADER PIN, RESISTOR VALUE (scripting.schematic_check).
        The same check runs in DRC as a SCHEMATIC rule."""
        from .schematic_check import check
        return check(self, cell_name=cell_name, path=path)

    def schematic_states(self, path: Optional[str] = None,
                         cell_name: Optional[str] = None) -> dict:
        """{ref: state} of every schematic part in the layout -- unplaced,
        placed, wrong (placed with another cell than the cell map gives),
        cant (no cell for it), header (the package, never placed) --
        against the netlist ``path`` (default: the last one read).
        scripting.schematic_place; Tools > Schematic Placement shows it."""
        from . import schematic_place as sp
        nl, p = sp.load_netlist(self, path)
        return sp.states(self, sp.parts(self, nl, p), cell_name)

    def place_from_schematic(self, ref: str, at=None, path: Optional[str] = None,
                             cell_name: Optional[str] = None, grid: int = 10):
        """Place schematic part ``ref`` near the parts it connects to (the
        centroid of their pins and its header pins' I/O pads, nearest free
        spot), or with nothing of it placed at ``at``. A printed resistor
        is built from its design. One undo step. Returns the sref, or None
        when it has no placed connections and no ``at``."""
        from . import schematic_place as sp
        nl, p = sp.load_netlist(self, path)
        return sp.place_near(self, ref, nl, sp.parts(self, nl, p), cell_name=cell_name,
                             at=at, path=p, grid=grid)

    def align_contacts(self, cell_name: Optional[str] = None, dry_run: bool = False,
                       max_shift: Optional[float] = None) -> dict:
        """Centre every crossover contact / via on the tracks that end on it
        (scripting.crossover.align_contacts): a contact a few um out of line
        with its track leaves a thin step of copper. One undo step. Returns
        {"aligned": [(x, y, dx, dy)], "left": [(x, y, why)]}."""
        from .crossover import align_contacts
        return align_contacts(self, cell_name=cell_name, dry_run=dry_run, max_shift=max_shift)

    def remove_leftovers(self, cell_name: Optional[str] = None, dry_run: bool = False) -> dict:
        """Take out what deleted bonds and crossovers left behind: bond balls
        with no wire, bond fingers / lands no bond or track uses, crossover
        contact squares with no 2nd-conductor track, and dielectric strips
        with no 2nd conductor over them (scripting.orphans). One undo step.
        Returns {"balls", "fingers", "contacts", "strips"}: counts (with
        ``dry_run``, found but left in place)."""
        from .orphans import find_leftovers, remove_leftovers
        name = cell_name or self.current_cell_name
        if name is None:
            raise LayoutError("no current cell")
        if dry_run:
            return {k: len(v) for k, v in find_leftovers(self.library, name).items()}
        with self._batch():
            n = remove_leftovers(self.library, name)
        self._notify()
        return n

    def shorts_overlay(self, cell_name: Optional[str] = None, shorts=None) -> list:
        """What Highlight Shorts draws: one dict per short circuit --
        {"nets", "pins", "at", "where", "pieces", "cell_name"}, ``pieces``
        [(layer, shapely Polygon)] every piece of copper of the shorted
        group (the joined nets), ``at`` where the nets meet (see
        find_shorts()). ``shorts``: find_shorts()'s result if you already
        have it. [] when there are no shorts. Never edits the design."""
        name = cell_name or self.current_cell_name
        if shorts is None:
            shorts = self.find_shorts(cell_name=name)
        if not shorts:
            return []
        tracer = self.net_tracer(cell_name=name)
        out = []
        for x in shorts:
            tr = None
            for ps in x.get("pins", {}).values():
                for p in ps:
                    tr = tracer.trace_pin(p)
                    if tr is not None:
                        break
                if tr is not None:
                    break
            out.append({"nets": list(x["nets"]), "pins": x.get("pins", {}),
                        "at": list(x.get("at") or []), "where": list(x.get("where") or []),
                        "pieces": list(tr.pieces) if tr is not None else [],
                        "cell_name": name})
        return out

    def extract_netlist(self, conductor_layers=None, cell_name: Optional[str] = None,
                        include_bonds: bool = True) -> List["Net"]:
        """Extract the electrical netlist of `cell_name` (default: the
        current cell), as seen across `conductor_layers` -- an iterable
        of layer numbers or names (each resolved the same way every
        other layer argument in this API is). See hlayout.core.netlist
        for exactly how this works: every touching/overlapping piece of
        copper on those layers becomes one Net, and Rectangle.pin/
        Polygon.pin plus the owning SRef's .label identify each net's
        members as RefDes.Pin.

        `conductor_layers=None` uses the design's saved selection (the
        Conductor checkboxes in Tools > Extract Netlist...,
        techfile.load_netlist_settings()); otherwise pass the layers
        explicitly -- e.g. `s.extract_netlist([31])` for a
        design whose Resistor Geometry Rules... conductor_layer is 31,
        or `s.extract_netlist([0, 1])` for a two-layer Route (2-Layer)
        design.

        Returns a list of hlayout.core.netlist.Net (each has .id,
        .pins -- a list of NetPin(ref_des, pin) -- and
        .unresolved_count for members whose owning instance has no ref
        designator yet). A pin whose own shape isn't on any of
        `conductor_layers` is reported in one final Net(id="UNASSIGNED")
        rather than silently dropped -- see extract_netlist()'s own
        docstring. Requires the shapely package (see mask_op()).

        `include_bonds` (default True): if Setup > Technology Properties (Wire Bonds tab) has
        a bond layer configured, it's added to `conductor_layers`
        automatically so every WIRE BOND (wire_bond()/BOND) is treated
        as conductor and its net is reported straight through to the
        die pin it lands on. Only a bond's two ENDS connect (the wire
        flies over whatever lies between), and the rules' isolated pad
        layers (die pads, header pins), if set, are kept isolated from
        the substrate copper underneath -- see hlayout.core.netlist. Pass include_bonds=False to see
        only the conductor layers you named (bond layer then treated as
        plain copper only if you list it)."""
        from ..core.netlist import extract_netlist as _extract_netlist

        if conductor_layers is None:
            # The design's saved Tools > Extract Netlist... selection
            # (load_netlist_settings) -- the same layers the dialog's
            # Conductor checkboxes show.
            conductor_layers = load_netlist_settings(self.library)["conductor_layers"]
            if not conductor_layers:
                raise LayoutError(
                    "no conductor layers given and none saved -- pass a layer "
                    "list or tick them in Tools > Extract Netlist..."
                )
        cell = self.library.get_cell(cell_name) if cell_name else self.cell
        resolved = [self.library.layers.resolve(l) for l in conductor_layers]
        rules = load_bond_rules(self.library)
        die_pads = list(rules.get("die_pad_layers", []))
        b_layer = int(rules["layer"]) if include_bonds else -1
        return _extract_netlist(self.library, cell, resolved,
                                bond_layer=b_layer if b_layer >= 0 else None,
                                die_pad_layers=die_pads)

    def export_netlist(self, nets: List["Net"], path: str, fmt: Optional[str] = None,
                       cell_name: Optional[str] = None) -> str:
        """Write `nets` (from extract_netlist()) to a file another tool can
        read -- see hlayout.io.netlistio. `fmt` is "csv", "report",
        "kicad" or "tango"; None picks it from the extension (.csv, .txt,
        .net = KiCad, .tng = Tango/Protel). `cell_name` (default: the
        current cell) supplies the component list the EDA formats need.
        Returns the format written."""
        from ..io.netlistio import write_netlist
        from ..io.techfile import load_netlist_settings
        cell = cell_name or self.current_cell_name or ""
        layers = load_netlist_settings(self.library)["conductor_layers"]
        return write_netlist(nets, path, fmt=fmt, library=self.library, cell_name=cell,
                             design=self.library.name, layers=layers)

    def export_netlist_csv(self, nets: List["Net"], path: str) -> None:
        """Write `nets` (as returned by extract_netlist()) to a CSV file,
        one row per (net, ref_des, pin) -- net, ref_des, pin columns,
        matching the row-per-item convention of the Resistor Designer's
        own CSV export. A net with no pins at all (rare -- copper with
        no numbered pad touching it anywhere) still gets one row with
        empty ref_des/pin columns, so the net's existence isn't lost."""
        import csv

        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["net", "ref_des", "pin"])
            for net in nets:
                if not net.pins:
                    writer.writerow([net.id, "", ""])
                    continue
                for p in net.pins:
                    writer.writerow([net.id, p.ref_des, p.pin])

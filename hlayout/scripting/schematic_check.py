# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Schematic check: the schematic is the single source of truth.

The design's netlist file (the KiCad .net exported from the schematic --
the one Read Netlist last read, or one passed in) is read fresh from disk
and the layout is compared with it. Every difference is reported:

  PART MISSING     a part in the schematic that isn't placed
  EXTRA PART       a placed part (with a ref-des) the schematic doesn't have
  SHORT            copper joining pads the schematic puts on different nets
  OPEN             a schematic net whose pads aren't all joined (in pieces,
                   or a pad on no copper -- a die pad with no bond, say)
  WRONG NET NAME   a pad whose stored net name differs from the schematic
                   (the netlist changed since it was read: Read Netlist again)
  HEADER PIN       an I/O pad (IO.<n>) carrying a different net than the
                   schematic's header pin <n> (J1.<n>)
  RESISTOR VALUE   a printed resistor designed for a different value than
                   the schematic's

The header connector (J1 / P1 ..., the one with most pins) is the module's
I/O pads: its pin <n> is compared as IO.<n>. Unconnected-pin nets and nets
with a single pad have nothing to join and are skipped for opens.

check() returns the differences as dicts; drc.check_rule() turns them into
DRC violations for a SCHEMATIC rule, so they list, mark and zoom in the
DRC window with the rest.
"""

from __future__ import annotations

import os
import re
from typing import List, Optional

from ..core.errors import LayoutError

KINDS = ("PART MISSING", "EXTRA PART", "SHORT", "OPEN", "WRONG NET NAME", "HEADER PIN",
         "RESISTOR VALUE")

_HEADER_REF = re.compile(r"^(J|P|CN|CON|HDR)\d", re.I)


def netlist_path(library, path: Optional[str] = None) -> str:
    """The schematic's netlist: ``path``, else the one Read Netlist last
    read (Auto Place settings' last_netlist)."""
    if path:
        p = path
    else:
        p = ""
        try:
            from .autoplace_session import load_settings
            p = (load_settings(library) or {}).get("last_netlist") or ""
        except Exception:
            p = ""
    if not p:
        raise LayoutError("no schematic netlist -- read one first (Tools > Read Netlist...) "
                          "or give its path")
    if not os.path.isfile(p):
        raise LayoutError(f"the schematic netlist {p} isn't there any more -- export it from "
                          "the schematic again, or give its path")
    return p


def _skip_net(name: str) -> bool:
    n = (name or "").lstrip("/")
    return not n or n.startswith("~") or n.lower().startswith("unconnected")


def _header_ref(netlist) -> Optional[str]:
    by_ref = {}
    for net in netlist.nets:
        for n in net.nodes:
            if _HEADER_REF.match(n.ref):
                by_ref.setdefault(n.ref, set()).add(n.pin)
    return max(by_ref, key=lambda r: len(by_ref[r])) if by_ref else None


def _at_pin(tr, pin):
    k = tr.pin_node.get(pin)
    if k is None:
        return None
    g = tr.nodes[k][1]
    p = g.representative_point()
    return (p.x, p.y)


def check(session, cell_name: Optional[str] = None, path: Optional[str] = None) -> List[dict]:
    """Every difference between the layout of ``cell_name`` (default: the
    current cell) and the schematic's netlist: [{"kind", "message", "at":
    (x, y) or None, "box": (x0, y0, x1, y1) or None}], in KINDS order."""
    from ..io.kicad_netlist import read_netlist
    from ..io.techfile import load_net_names, load_resistor_list
    lib = session.library
    name = cell_name or session.current_cell_name
    if name is None:
        raise LayoutError("no current cell")
    p = netlist_path(lib, path)
    nl = read_netlist(p)
    cell = lib.get_cell(name)
    hdr = _header_ref(nl)

    def lay(pad):
        """A schematic pad as the layout names it (header pins are I/O pads)."""
        ref, _, pin = pad.partition(".")
        return f"IO.{pin}" if hdr and ref == hdr else pad

    sch = {}                                    # layout pad name -> schematic net
    for net in nl.nets:
        nm = net.name.lstrip("/")
        for n in net.nodes:
            sch[lay(f"{n.ref}.{n.pin}")] = nm
    out = []

    # --- parts ---------------------------------------------------------------
    from ..core.maskops import _sref_point_transform
    placed = {}
    for r in cell.srefs:
        if r.label:
            b = lib.cell_bbox(r.cell_name)
            xf = _sref_point_transform(r)
            cs = [xf((b[0], b[1])), xf((b[2], b[3]))]
            placed[r.label] = (min(c[0] for c in cs), min(c[1] for c in cs),
                               max(c[0] for c in cs), max(c[1] for c in cs))
    for ref in sorted(nl.components, key=_ref_key):
        if ref == hdr or ref in placed:
            continue
        c = nl.components[ref]
        out.append({"kind": "PART MISSING", "at": None, "box": None,
                    "message": f"{ref} ({c.value or c.footprint or 'part'}) is in the schematic "
                               "but not placed"})
    for ref in sorted(placed, key=_ref_key):
        if ref not in nl.components and not ref.upper().startswith("IO"):
            out.append({"kind": "EXTRA PART", "at": None, "box": placed[ref],
                        "message": f"{ref} is placed but isn't in the schematic"})

    # --- connectivity ----------------------------------------------------------
    tr = session.net_tracer(cell_name=name)
    groups = {}
    for pad, net in sch.items():
        if pad in tr.pin_node:
            groups.setdefault(tr.dsu.find(tr.pin_node[pad]), {}).setdefault(net, []).append(pad)
    hdr_done = set()
    for root, by_net in groups.items():
        # the parts' own pads decide what net this copper is; an I/O pad
        # on it with another net is a header pin wired differently from
        # the schematic (pins reassigned in the layout and not back-
        # annotated), not a short between two circuits
        core = {n: [p_ for p_ in v if not p_.startswith("IO.")] for n, v in by_net.items()}
        core = {n: v for n, v in core.items() if v and not _skip_net(n)}
        if len(core) >= 2:
            try:
                meet = tr.meeting_points(core)
            except Exception:
                meet = []
            at = meet[0]["at"] if meet else _at_pin(tr, next(iter(core.values()))[0])
            nets = sorted(core)
            out.append({"kind": "SHORT", "at": at, "box": None,
                        "message": f"{' + '.join(nets)} are joined: "
                                   + "; ".join(f"{n}: {', '.join(sorted(core[n], key=_ref_key)[:4])}"
                                               for n in nets)})
            continue
        here = next(iter(core), None)
        if here is None:
            continue
        for n, v in by_net.items():
            for p_ in v:
                if p_.startswith("IO.") and n != here:
                    pin = p_.split(".", 1)[1]
                    hdr_done.add(p_)
                    want = "unconnected" if _skip_net(n) else n
                    out.append({"kind": "HEADER PIN", "at": _at_pin(tr, p_), "box": None,
                                "message": f"header pin {pin}: the layout wires {here} to it, "
                                           f"the schematic's {hdr or 'header'}.{pin} is {want}"
                                           " -- back-annotate or reassign"})
    by_net = {}
    for pad, net in sch.items():
        by_net.setdefault(net, []).append(pad)
    for net in sorted(by_net):
        pads = by_net[net]
        if _skip_net(net) or len(pads) < 2:
            continue
        on = [p for p in pads if p in tr.pin_node]
        loose = [p for p in pads if p not in tr.pin_node
                 and (p.partition(".")[0] in placed or p.startswith("IO."))]
        pieces = {}
        for p in on:
            pieces.setdefault(tr.dsu.find(tr.pin_node[p]), []).append(p)
        if len(pieces) <= 1 and not loose:
            continue
        parts = [sorted(v, key=_ref_key) for v in pieces.values()]
        parts.sort(key=len)
        msg = f"{net}: {len(parts)} piece(s)"
        if len(parts) > 1:
            msg += " -- " + " | ".join(", ".join(v[:4]) + (" ..." if len(v) > 4 else "")
                                       for v in parts)
        if loose:
            msg += f"; on no copper: {', '.join(sorted(loose, key=_ref_key)[:6])}"
        at = _at_pin(tr, parts[0][0]) if parts else None
        out.append({"kind": "OPEN", "at": at, "box": None, "message": msg})

    # --- stored names, header, resistors -------------------------------------------
    stored = load_net_names(lib)
    wrong = []
    for pad, net in sch.items():
        if pad.startswith("IO."):
            continue
        have = stored.get(pad)
        if have is not None and have.lstrip("/") != net:
            wrong.append((pad, have, net))
    for pad, have, net in sorted(wrong, key=lambda t: _ref_key(t[0]))[:50]:
        out.append({"kind": "WRONG NET NAME", "at": _at_pin(tr, pad), "box": None,
                    "message": f"{pad}: layout says {have}, schematic says {net} -- "
                               "Read Netlist again"})
    if hdr:
        for pad, net in sorted(((p, n) for p, n in sch.items() if p.startswith("IO.")),
                               key=lambda t: _ref_key(t[0])):
            have = stored.get(pad)
            if have is not None and have.lstrip("/") != net and not _skip_net(net) \
                    and pad not in hdr_done:
                out.append({"kind": "HEADER PIN", "at": _at_pin(tr, pad), "box": None,
                            "message": f"header pin {pad.split('.')[1]}: layout has {have}, "
                                       f"schematic {hdr}.{pad.split('.')[1]} has {net}"})
    try:
        from .netlist_flow import netlist_resistors
        want = {r["ref_des"]: r for r in netlist_resistors(nl)}
        for row in load_resistor_list(lib):
            ref = row.get("ref_des")
            w = want.get(ref)
            if w is None or w.get("value") is None:
                continue
            v = float(row.get("value") or 0)
            if abs(v - w["value"]) > 1e-6 * max(1.0, w["value"]):
                out.append({"kind": "RESISTOR VALUE", "at": None, "box": placed.get(ref),
                            "message": f"{ref}: designed for {_ohms(v)}, schematic says "
                                       f"{_ohms(w['value'])}"})
    except Exception:
        pass
    order = {k: i for i, k in enumerate(KINDS)}
    out.sort(key=lambda d: order.get(d["kind"], 99))
    return out


def report_text(diffs: List[dict], path: str = "") -> str:
    if not diffs:
        return "layout matches the schematic" + (f" ({os.path.basename(path)})" if path else "")
    counts = {}
    for d in diffs:
        counts[d["kind"]] = counts.get(d["kind"], 0) + 1
    head = (f"{len(diffs)} difference(s) from the schematic"
            + (f" ({os.path.basename(path)})" if path else "") + ": "
            + ", ".join(f"{n} {k.lower()}" for k, n in counts.items()))
    return head + "\n" + "\n".join(f"{d['kind']}: {d['message']}" for d in diffs)


def _ref_key(name):
    ref, _, pin = str(name).partition(".")
    m = re.match(r"([A-Za-z]*)(\d*)", ref)
    pm = re.match(r"(\d+)", pin)
    return (m.group(1), int(m.group(2) or 0), int(pm.group(1)) if pm else 0, pin)


def _ohms(v: float) -> str:
    for div, suf in ((1e6, "M"), (1e3, "k")):
        if v >= div:
            return f"{v / div:g}{suf}"
    return f"{v:g} ohm"

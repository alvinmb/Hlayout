# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Artwork export (Gerber, DXF): on the dielectric layer only the
generated fill (datatype 1) is printed -- the keep-out areas drawn round
components and printed resistors (datatype 0, the fill's inputs) are not."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

GDS = os.path.join(os.path.dirname(__file__), "..", "LAYOUT_EXAMPLES",
                   "example_op_amp_C&W", "op_amp_C&W.gds")


def _design():
    if not os.path.isfile(GDS):
        pytest.skip("op_amp example not present")
    from hlayout.scripting.api import Session
    s = Session.open_design(GDS)
    from hlayout.io.gerberio import printed_filter
    diel, _keep = printed_filter(s.library)
    if diel is None:
        pytest.skip("no dielectric layer")
    top = s.current_cell_name or "TOP"
    return s, top, diel


def _add_keepout_and_fill(s, top, diel):
    """A 3 mm keep-out square (datatype 0) and a 1 mm fill square
    (datatype 1) on the dielectric, far from everything else."""
    cell = s.library.cells[top]
    cell.add_rectangle(diel, 90000, 90000, 93000, 93000, datatype=0)
    cell.add_rectangle(diel, 100000, 100000, 101000, 101000, datatype=1)


def test_gerber_dielectric_is_the_fill_only(tmp_path):
    from hlayout.io.gerberio import _flatten_layer_data, write_gerber_layers
    s, top, diel = _design()
    _add_keepout_and_fill(s, top, diel)
    for layers in (None, [diel]):
        polys, _paths, _t = _flatten_layer_data(s.library, top, layers=layers)
        pts = [p for ring in polys.get(diel, []) for p in ring]
        assert any(x >= 100000 for x, _y in pts)                  # the fill is there
        assert not any(90000 <= x <= 93000 and 90000 <= y <= 93000
                       for x, y in pts)                            # the keep-out isn't
        # nothing drawn as datatype 0 on the dielectric is in it
        dt0 = [sh for c in s.library.cells.values() for sh in c.shapes
               if sh.layer == diel and int(getattr(sh, "datatype", 0) or 0) == 0]
        assert dt0
    written, _ = write_gerber_layers(s.library, top, str(tmp_path / "x"), layers=[diel])
    assert written and written[0][0] == diel


def test_dxf_dielectric_is_the_fill_only(tmp_path):
    from hlayout.io.dxfio import _merged_layer_rings
    s, top, diel = _design()
    _add_keepout_and_fill(s, top, diel)
    rings = _merged_layer_rings(s.library, s.library.cells[top], diel)
    pts = [p for r in rings for p in r]
    assert any(x >= 100000 for x, _y in pts)
    assert not any(90000 <= x <= 93000 and 90000 <= y <= 93000 for x, y in pts)


def test_gerber_job_file_lists_every_layer_for_kicad(tmp_path):
    """Every Gerber export also writes <prefix>.gbrjob (Gerber X2 job file,
    JSON) listing its files in print order with their file function, and
    each layer file carries its X2 attributes -- KiCad's GerbView opens
    the set with File > Open Gerber Job File."""
    import json
    from hlayout.io.gerberio import gerber_job_path, write_gerber_layers
    s, top, diel = _design()
    prefix = str(tmp_path / "opamp")
    written, _ = write_gerber_layers(s.library, top, prefix)
    assert written
    job = json.load(open(gerber_job_path(prefix), encoding="utf-8"))
    assert job["Header"]["GenerationSoftware"]["Application"] == "HLayout"
    files = job["FilesAttributes"]
    assert [f["Path"] for f in files] == [os.path.basename(p) for _n, p in written]
    assert all(os.path.isfile(tmp_path / f["Path"]) for f in files)
    funcs = {n: f["FileFunction"] for (n, _p), f in zip(written, files)}
    from hlayout.io.techfile import load_route_rules
    la = load_route_rules(s.library).get("layer_a")
    if la in funcs:
        assert funcs[la] == "Copper,L1,Top"
    if diel in funcs:
        assert funcs[diel] == "Other,Dielectric"
    assert all(f["FilePolarity"] == "Positive" for f in files)
    assert job["GeneralSpecs"]["Size"]["X"] > 0 and job["GeneralSpecs"]["Size"]["Y"] > 0
    head = open(written[0][1]).read().split("%FSLAX46Y46*%")[0]
    assert "%TF.FileFunction," in head and "%TF.GenerationSoftware,HLayout,HLayout," in head
    assert "%TF.FilePolarity,Positive*%" in head


def test_gerber_job_file_can_be_turned_off(tmp_path):
    from hlayout.io.gerberio import gerber_job_path, write_gerber_layers
    s, top, _diel = _design()
    prefix = str(tmp_path / "nojob")
    written, _ = write_gerber_layers(s.library, top, prefix, job=False)
    assert written and not os.path.exists(gerber_job_path(prefix))

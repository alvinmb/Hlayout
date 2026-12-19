# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Auto Place and KiCad local nets: KiCad names a net local to a sheet
"/NAME" ("/GND", "/V+"); Read Netlist and the I/O pads (IO.<pin>) store it
as "NAME". Auto Place must treat the two as one net -- class it by its bare
name and anchor it to the header pads that carry it."""
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hlayout.scripting.autoplace_session import _net_class      # noqa: E402


def _net(name, cls=""):
    return NS(name=name, cls=cls, nodes=[NS(pintype="passive"), NS(pintype="passive")])


def test_a_local_net_is_classed_by_its_bare_name():
    assert _net_class(_net("/GND"), {}) == "ground"
    assert _net_class(_net("/V+"), {}) == "power"
    assert _net_class(_net("/V-"), {}) == "power"
    assert _net_class(_net("/LOW_PASS"), {}) == "signal"
    assert _net_class(_net("GND"), {}) == "ground"          # global names unchanged

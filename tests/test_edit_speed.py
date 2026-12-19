"""Edit-command speed-ups: one GUI refresh per command line
(Session.deferred_notify), the shared net tracer, the incremental undo
snapshots, and the indexed bond_landings -- each checked against what it
replaces."""
from hlayout.gui.commands import CommandInterpreter
from hlayout.scripting.api import Session


def _session():
    s = Session.new("T")
    s.new_cell("TOP")
    return s


def test_deferred_notify_fires_once_and_only_on_change():
    s = _session()
    calls = []
    s.on_change(lambda: calls.append(1))
    with s.deferred_notify() as d:
        s.rect(3, 0, 0, 100, 100)
        s.rect(3, 200, 0, 300, 100)
        with s.deferred_notify() as inner:          # nested: only the outer fires
            s.rect(3, 400, 0, 500, 100)
        assert not inner.fired
        assert calls == []
    assert d.fired and calls == [1]
    with s.deferred_notify() as d2:                 # nothing changed: nothing fired
        pass
    assert not d2.fired and calls == [1]
    s.rect(3, 600, 0, 700, 100)                     # outside a block: as before
    assert calls == [1, 1]


def test_command_line_refreshes_once():
    s = _session()
    session_cb, interp_cb = [], []
    s.on_change(lambda: session_cb.append(1))
    ci = CommandInterpreter(s, console=None, on_change=lambda: interp_cb.append(1))
    assert not ci.run("RECT 3 0,0 100,50").startswith("error")
    # was two refreshes (the session's and the interpreter's); now one
    assert len(session_cb) + len(interp_cb) == 1
    session_cb.clear()
    interp_cb.clear()
    ci.run("DRC")                                   # changes nothing in the session
    assert len(session_cb) + len(interp_cb) <= 1


def test_deferred_notify_fires_after_an_error():
    s = _session()
    calls = []
    s.on_change(lambda: calls.append(1))
    try:
        with s.deferred_notify():
            s.rect(3, 0, 0, 100, 100)
            raise ValueError("boom")
    except ValueError:
        pass
    assert calls == [1]


def _bond_landings_bruteforce(s, cell_name, tol=50.0):
    """The all-pairs bond_landings before the spatial index (reference)."""
    from hlayout.core.netlist import _Flat, _flatten
    from hlayout.io.techfile import load_bond_rules
    br = load_bond_rules(s.library)
    blay = int(br["layer"])
    pad_layers = {int(l) for l in (br.get("die_pad_layers") or []) if int(l) >= 0}
    flat = _Flat()
    _flatten(s.library, s.library.get_cell(cell_name), set(), pad_layers, blay, flat)
    pads = flat.pads
    geoms = [p[0] for p in pads]
    outline = [any(j != i and geoms[j].area < g.area and g.contains(geoms[j].centroid)
                   for j in range(len(geoms))) for i, g in enumerate(geoms)]

    def pad_at(land):
        hit = [i for i, g in enumerate(geoms) if not outline[i] and g.intersects(land)]
        if not hit:
            return None
        i = min(hit, key=lambda k: geoms[k].area)
        names = [f"{p.ref_des}.{p.pin}" for p in pads[i][2] if p.ref_des and p.pin]
        return names[0] if names else ""
    out = []

    def add(xy, pad):
        for L in out:
            if abs(L[0] - xy[0]) <= tol and abs(L[1] - xy[1]) <= tol:
                if pad and pad not in L[2]:
                    L[2].append(pad)
                return
        out.append([xy[0], xy[1], [pad] if pad else []])
    for (ga, xa), (gb, xb) in flat.bonds:
        pa, pb = pad_at(ga), pad_at(gb)
        if pa is not None and pb is None:
            add(xb, pa)
        elif pb is not None and pa is None:
            add(xa, pb)
        elif pa is None and pb is None:
            add(xa, "")
            add(xb, "")
    return out


def test_bond_landings_matches_bruteforce():
    import os
    import pytest
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "LAYOUT_EXAMPLES", "example_op_amp_C&W", "op_amp_C&W.gds")
    if not os.path.exists(path):
        pytest.skip("example design not present")
    s = Session.open_design(path)
    top = s.library.top_cell_name
    for tol in (50.0, 400.0):
        assert s.bond_landings(cell_name=top, tol=tol) == _bond_landings_bruteforce(s, top, tol)


def _two_pad_session():
    s = Session.new("T")
    s.new_cell("TOP")
    s.rect(3, 0, 0, 1000, 1000, pin="1")
    s.rect(3, 5000, 0, 6000, 1000, pin="2")
    s.library.tech_params.setdefault("route_rules", {}).update(layer_a=3, layer_b=-1)
    return s


def test_net_tracer_is_shared_until_the_design_changes():
    s = _two_pad_session()
    t1 = s.net_tracer(layers=[3])
    assert s.net_tracer(layers=[3]) is t1                 # same design: same tracer
    a = t1.node_at(500, 500)
    assert t1.dsu.find(a) != t1.dsu.find(t1.node_at(5500, 500))
    s.path(3, [(1000, 500), (5000, 500)], 300)            # join the pads
    t2 = s.net_tracer(layers=[3])
    assert t2 is not t1
    assert t2.dsu.find(t2.node_at(500, 500)) == t2.dsu.find(t2.node_at(5500, 500))
    s.undo()                                              # back to apart
    t3 = s.net_tracer(layers=[3])
    assert t3.dsu.find(t3.node_at(500, 500)) != t3.dsu.find(t3.node_at(5500, 500))
    pts = s.cell.shapes[0].points                         # an edit made in place
    s.cell.shapes[0].points = [(x, y + 1) for x, y in pts]
    assert s.net_tracer(layers=[3]) is not t3


def test_net_tracer_sees_a_change_inside_a_placed_cell():
    s = Session.new("T")
    s.new_cell("PART")
    s.rect(3, 0, 0, 1000, 1000)
    s.new_cell("TOP")
    s.sref("PART", (0, 0), label="U1")
    t1 = s.net_tracer(layers=[3])
    s.library.get_cell("PART").shapes[0].points = [(0, 0), (2000, 0), (2000, 1000), (0, 1000)]
    t2 = s.net_tracer(layers=[3])
    assert t2 is not t1
    assert t2.node_at(1500, 500) is not None and t1.node_at(1500, 500) is None


def test_transform_geom_vectorised_is_bit_identical():
    from shapely.geometry import LineString, Polygon as SP
    from hlayout.core.hierarchy import chain_transform, sref_transform
    from hlayout.core.maskops import _shapely_transform, _transform_geom

    class Ref:
        def __init__(self, rot, mag, origin, xr):
            self.rotation, self.magnification, self.origin, self.x_reflection = rot, mag, origin, xr
    geoms = [LineString([(i * 37.3, (i % 7) * 11.1) for i in range(40)]).buffer(150),
             SP([(0, 0), (1234.5, 0), (1234.5, 77.25), (0, 77.25)])]
    for rot in (0, 90, 180, 270, 33.3):
        for xr in (False, True):
            f = chain_transform(sref_transform(Ref(270, 1.0, (-500, 321), False)),
                                Ref(rot, 1.5, (12345.5, 678.25), xr))
            for g in geoms:
                ref = _shapely_transform(lambda x, y, z=None: f((x, y)), g)
                assert _transform_geom(g, f).wkb == ref.wkb

    def scalar_only(pt):                                  # can't take arrays: falls back
        x, y = pt
        return (float(x) + 1.0, float(y) - 2.0)
    g = geoms[1]
    assert _transform_geom(g, scalar_only).wkb == \
        _shapely_transform(lambda x, y, z=None: scalar_only((x, y)), g).wkb

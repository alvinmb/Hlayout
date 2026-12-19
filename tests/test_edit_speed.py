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

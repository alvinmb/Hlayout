# HLayout - thick-film hybrid circuit layout
# Copyright (C) 2026 Alvin Brown
# SPDX-License-Identifier: GPL-3.0-or-later

"""Auto Place keeps the best of several tries (Placer.run_tries): fewest SLI
crossings, then shortest nets -- what ranked its seeds by connections routed
(2026-12-04 bench, _bench/schem)."""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hlayout.core.autoplace import Part, PNet, Placer


def _placer(seed=3):
    """Eight two-pin parts and twelve nets on a 10 x 10 mm region: enough
    for the tries to differ."""
    rnd = random.Random(7)
    box = (-300.0, -200.0, 300.0, 200.0)
    parts = [Part(f"P{i}", "C", "smd", box, {"1": (-250.0, 0.0), "2": (250.0, 0.0)})
             for i in range(8)]
    nets = []
    for k in range(12):
        a, b = rnd.sample(range(8), 2)
        nets.append(PNet(f"N{k}", 1.0, [(a, rnd.choice("12")), (b, rnd.choice("12"))]))
    nets.append(PNet("IO", 1.0, [(0, "1")], [(0.0, 5000.0)]))
    return Placer(parts, nets, (0, 0, 10000, 10000), grid=100.0, seed=seed, cross_weight=2000.0)


def test_one_try_is_exactly_run():
    a, b = _placer(), _placer()
    a.run(effort=0.3)
    b.run_tries(tries=1, effort=0.3)
    assert [(p.x, p.y, p.rot) for p in a.parts] == [(p.x, p.y, p.rot) for p in b.parts]
    assert len(b.tries) == 1


def test_the_best_of_the_tries_is_kept_and_the_first_try_is_run():
    one = _placer()
    one.run(effort=0.3)
    p = _placer()
    p.run_tries(tries=3, effort=0.3)
    assert [t["try"] for t in p.tries] == [1, 2, 3]
    assert p.tries[0]["crossings"] == one.crossings()          # try 1 = run()
    key = lambda t: (not t["legal"], t["crossings"], t["length"])
    best = min(p.tries, key=key)
    assert p.best_try == best["try"]
    assert (p.crossings(), round(p.wirelength())) == (best["crossings"], best["length"])
    assert p.score() <= one.score()


def test_by_cost_when_crossings_are_just_vias():
    p = _placer()
    p.run_tries(tries=3, effort=0.3, by_crossings=False)
    best = min(p.tries, key=lambda t: (not t["legal"], t["cost"]))
    assert p.best_try == best["try"]

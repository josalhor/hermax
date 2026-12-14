"""Regression coverage for dense screening and objective-list maintenance."""

from itertools import product
import random

import pytest

from hermax.formula import WCNF
from hermax.core.ipamir_solver_interface import SolveStatus


@pytest.mark.parametrize("seed", range(48))
def test_dense_screening_incremental(seed):
    native = pytest.importorskip("hermax.core.coretrail_native")
    rng = random.Random(52000 + seed)
    n = 6
    f = WCNF()
    f.nv = n
    hard = [[-i, -(i + 1)] for i in range(1, n)]
    for cl in hard:
        f.append(cl)
    weights = {v: rng.randrange(1, 6) for v in range(1, n + 1)}
    weights[-2] = 3
    for v, w in weights.items():
        f.append([v], weight=w)
    s = native.CoreTrail(
        f,
        solver="g4",
        adapt=bool(seed % 2),
        exhaust=bool(seed % 3),
        minz=False,
        blo="div",
        trim=0,
        full_stratified=bool(seed % 5),
        nohard=True,
    )
    try:
        for i in range(8):
            if i:
                v = rng.choice((-1, 1)) * rng.randint(1, n)
                w = rng.randrange(6)
                weights[v] = w
                s.set_soft(v, w)
                if i % 3 == 0:
                    cl = [v, rng.choice((-1, 1)) * rng.randint(1, n)]
                    hard.append(cl)
                    s.add_clause(cl)
            ass = [] if i % 2 == 0 else [rng.choice((-1, 1)) * rng.randint(1, n)]
            for a in (ass, []):
                possible = []
                for bits in product((-1, 1), repeat=n):
                    model = {j * b for j, b in enumerate(bits, 1)}
                    if all(v in model for v in a) and all(
                        any(v in model for v in cl) for cl in hard
                    ):
                        possible.append(sum(w for v, w in weights.items() if v not in model))
                expected = min(possible, default=None)
                ok = s.solve(assumptions=a)
                if expected is None:
                    assert not ok and s.get_status() == int(SolveStatus.UNSAT)
                else:
                    assert ok and s.get_status() == int(SolveStatus.OPTIMUM)
                    assert s.get_cost() == expected
                    model = set(s.get_model())
                    assert all(v in model for v in a)
                    assert all(any(v in model for v in cl) for cl in hard)
                    assert sum(w for v, w in weights.items() if v not in model) == expected
    finally:
        s.close()

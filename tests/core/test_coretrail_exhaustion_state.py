"""Fresh feasibility and exhaustion must preserve incremental query semantics."""

import itertools

import pytest

from hermax.formula import WCNF
from hermax.core.ipamir_solver_interface import SolveStatus


def make_solver(f, **opts):
    native = pytest.importorskip("hermax.core.coretrail_native")
    config = dict(
        solver="g4",
        adapt=False,
        exhaust=True,
        minz=False,
        blo="div",
        trim=0,
        full_stratified=True,
        nohard=True,
    )
    config.update(opts)
    return native.CoreTrail(f, **config)


@pytest.mark.parametrize("adapt,full", itertools.product((False, True), repeat=2))
def test_exhaustion_discovers_hard_unsat(adapt, full):
    f = WCNF()
    for cl in [[-1, -2], [3, 4], [-3, 4], [3, -4], [-3, -4]]:
        f.append(cl)
    for v in (1, 2):
        f.append([v], weight=1)
    s = make_solver(f, adapt=adapt, full_stratified=full)
    try:
        assert not s.solve()
        assert s.get_status() == int(SolveStatus.UNSAT)
        for v, w, ass in [(1, 2, []), (2, 0, [1]), (1, 0, []), (2, 3, [-2])]:
            s.set_soft(v, w)
            assert not s.solve(assumptions=ass)
            assert s.get_status() == int(SolveStatus.UNSAT)
    finally:
        s.close()


@pytest.mark.parametrize("full,minz,adapt", itertools.product((False, True), repeat=3))
def test_exhaustion_rollback_and_assumptions(full, minz, adapt):
    n = 5
    f = WCNF()
    hard = [[-a, -b] for a, b in itertools.combinations(range(1, n + 1), 2)]
    for cl in hard:
        f.append(cl)
    weights = {i: 2 for i in range(1, n + 1)}
    for v, w in weights.items():
        f.append([v], weight=w)
    s = make_solver(f, full_stratified=full, minz=minz, adapt=adapt)
    try:
        for v, w, ass in [
            (None, None, []),
            (1, 7, []),
            (2, 0, [3]),
            (3, 1, [1, 2]),
            (4, 8, []),
            (-1, 5, [-4]),
            (1, 0, []),
            (5, 0, [2]),
            (-1, 0, []),
        ]:
            if v is not None:
                weights[v] = w
                s.set_soft(v, w)
            for a in (ass, []):
                costs = []
                for bits in itertools.product((-1, 1), repeat=n):
                    m = {i * b for i, b in enumerate(bits, 1)}
                    if all(l in m for l in a) and all(any(l in m for l in cl) for cl in hard):
                        costs.append(sum(w for l, w in weights.items() if l not in m))
                ok = s.solve(assumptions=a)
                if costs:
                    assert ok and s.get_status() == int(SolveStatus.OPTIMUM)
                    assert s.get_cost() == min(costs)
                    m = set(s.get_model())
                    assert all(l in m for l in a)
                    assert sum(w for l, w in weights.items() if l not in m) == min(costs)
                else:
                    assert not ok and s.get_status() == int(SolveStatus.UNSAT)
    finally:
        s.close()

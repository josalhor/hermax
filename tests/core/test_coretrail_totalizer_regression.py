"""Exercise native CoreTrail's totalizer creation, growth and replay."""

from itertools import product
import random
import pytest

from hermax.core.coretrail_py import CoreTrailSolver
from hermax.formula import WCNF
from hermax.core.ipamir_solver_interface import SolveStatus


def brute(n, hard, weights, assumptions):
    best = None
    for bits in product((False, True), repeat=n):

        def true(v):
            return bits[abs(v) - 1] == (v > 0)

        if not all(true(v) for v in assumptions):
            continue
        if not all(any(true(v) for v in cl) for cl in hard):
            continue
        cost = sum(w for v, w in weights.items() if not true(v))
        if best is None or cost < best:
            best = cost
    return best


@pytest.mark.parametrize("seed", range(32))
def test_coretrail_totalizer_incremental_optima(seed):
    if not CoreTrailSolver.is_available():
        pytest.skip("CoreTrail unavailable")
    rng = random.Random(48100 + seed)
    n = 6 + seed % 3
    # Positive soft units compete with hard clauses requiring some false
    # inputs. Also include negative objectives and replacements.
    hard = [[-v for v in rng.sample(range(1, n + 1), 3)] for _ in range(n)]
    f = WCNF()
    f.nv = n
    for cl in hard:
        f.append(cl)
    weights = {v: rng.randrange(1, 8) for v in range(1, n + 1)}
    s = CoreTrailSolver(f)
    try:
        for v, w in weights.items():
            s.set_soft(v, w)
        for step in range(7):
            if step:
                if step % 3 == 0:
                    cl = [rng.choice((-1, 1)) * v for v in rng.sample(range(1, n + 1), 2)]
                    hard.append(cl)
                    s.add_clause(cl)
                else:
                    v = rng.choice((-1, 1)) * rng.randint(1, n)
                    w = rng.randrange(0, 8)
                    weights[v] = w
                    s.set_soft(v, w)
            ass = [] if step % 2 == 0 else [rng.choice((-1, 1)) * rng.randint(1, n)]
            expected = brute(n, hard, weights, ass)
            ok = s.solve(assumptions=ass)
            if expected is None:
                assert not ok
            else:
                assert ok
                assert s.get_status() == SolveStatus.OPTIMUM
                assert s.get_cost() == expected
            # Releasing assumptions must restore the unconditional problem.
            expected = brute(n, hard, weights, [])
            ok = s.solve()
            if expected is None:
                assert not ok
            else:
                assert ok and s.get_cost() == expected
    finally:
        s.close()

from itertools import product
from hermax.encoder.card import ITotalizer
from pysat.solvers import Solver


def test_itotalizer_extend_preserves_existing_atmost_bound():
    with ITotalizer(lits=[1, 2], ubound=0, top_id=3) as totalizer:
        old_rhs = totalizer.rhs[0]
        totalizer.extend(lits=[3], ubound=1)
        with Solver(name="g3", bootstrap_with=totalizer.cnf.clauses) as solver:
            for a in product((-1, 1), repeat=3):
                assumptions = [i * v for i, v in enumerate(a, 1)]
                assert solver.solve(assumptions=assumptions + [-totalizer.rhs[1]]) == (
                    a.count(1) <= 1
                )
                assert solver.solve(assumptions=assumptions + [-old_rhs]) == (a[:2].count(1) == 0)

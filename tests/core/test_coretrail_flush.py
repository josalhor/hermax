import itertools
import random

import pytest

from hermax.core.coretrail_py import CoreTrailSolver
from hermax.core.ipamir_solver_interface import SolveStatus


def test_flush_does_not_search_or_invalidate_current_result():
    with_solver = CoreTrailSolver()
    try:
        with_solver.add_clause([1, 2])
        with_solver.add_soft_unit(-1, 2)
        with_solver.add_soft_unit(-2, 1)
        with_solver.flush()
        with_solver.flush()
        assert with_solver.get_status() == SolveStatus.UNKNOWN
        assert with_solver.solve()
        assert with_solver.get_cost() == 1
        previous = with_solver.get_model()
        with_solver.flush()
        assert with_solver.get_status() == SolveStatus.OPTIMUM
        assert with_solver.get_model() == previous
        assert with_solver.get_cost() == 1
        with_solver.add_clause([-2])
        with_solver.flush()
        assert with_solver.get_status() == SolveStatus.UNKNOWN
        assert with_solver.solve()
        assert with_solver.get_cost() == 2
        with_solver.add_clause([-1])
        with_solver.flush()
        assert with_solver.get_status() == SolveStatus.UNKNOWN
        assert not with_solver.solve()
        assert with_solver.get_status() == SolveStatus.UNSAT
    finally:
        with_solver.close()
    with pytest.raises(RuntimeError, match="closed"):
        with_solver.flush()


def test_native_flush_and_incremental_updates_match_brute_force():
    rng = random.Random(10101)
    n = 5
    assignments = tuple(itertools.product((False, True), repeat=n))

    def truth(assignment, lit):
        return assignment[abs(lit) - 1] == (lit > 0)

    def cost(hard, weights, assumptions):
        candidates = [
            sum(w for lit, w in weights.items() if not truth(a, lit))
            for a in assignments
            if all(truth(a, lit) for lit in assumptions)
            and all(any(truth(a, lit) for lit in clause) for clause in hard)
        ]
        return min(candidates) if candidates else None

    for _ in range(40):
        hard = []
        weights = {}
        direct, flushed = CoreTrailSolver(), CoreTrailSolver()
        try:
            for stage in range(6):
                for _ in range(2):
                    clause = [
                        rng.choice((-i, i)) for i in rng.sample(range(1, n + 1), rng.randint(1, 3))
                    ]
                    hard.append(clause)
                    direct.add_clause(clause)
                    flushed.add_clause(clause)
                for _ in range(3):
                    var = rng.randrange(1, n + 1)
                    lit = rng.choice((-var, var))
                    weight = rng.randrange(0, 5)
                    weights[lit] = weight
                    direct.set_soft(lit, weight)
                    flushed.set_soft(lit, weight)
                flushed.flush()
                flushed.flush()
                for assumptions in (
                    [],
                    [rng.choice((-1, 1))],
                    [rng.choice((-2, 2)), rng.choice((-3, 3))],
                ):
                    expected = cost(hard, weights, assumptions)
                    for solver in (direct, flushed):
                        assert solver.solve(assumptions=assumptions) == (expected is not None)
                        if expected is None:
                            assert solver.get_status() == SolveStatus.UNSAT
                        else:
                            assert solver.get_status() == SolveStatus.OPTIMUM
                            assert solver.get_cost() == expected
                        if solver is flushed:
                            solver.flush()
        finally:
            direct.close()
            flushed.close()

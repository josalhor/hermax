"""A time limit returns the best model found so far, for every incomplete solver."""

import random

import pytest

from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.non_incremental import incomplete


@pytest.mark.parametrize(
    "name", ["OpenWBOInc", "TTOpenWBOInc", "NuWLSCIBR", "SPBMaxSATCFPS", "Loandra"]
)
def test_time_limit_returns_the_best_model(name):
    solver_class = getattr(incomplete, name)
    if not solver_class.is_available():
        pytest.skip(f"{name} is not available in this build")
    # Easy to satisfy and far too large to solve to optimality in time.
    rng = random.Random(5)
    count = 2000
    solver = solver_class()
    for _ in range(4000):
        solver.add_clause([rng.choice((1, -1)) * v for v in rng.sample(range(1, count + 1), 3)])
    for _ in range(3000):
        clause = [rng.choice((1, -1)) * v for v in rng.sample(range(1, count + 1), 2)]
        solver.add_soft_relaxed(clause, rng.randint(1, 900), solver.new_var())
        clause = [-lit for lit in clause]
        solver.add_soft_relaxed(clause, rng.randint(1, 900), solver.new_var())
    try:
        # Loaded machines need time to start the worker. The adapter checks
        # the model against the hard clauses.
        assert solver.solve(time_limit=5)
        assert solver.get_status() == SolveStatus.INTERRUPTED_SAT
        assert solver.get_cost() > 0
        assert len(solver.get_model()) == solver.num_vars
    finally:
        solver.close()

import random
import sys

import pytest

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.non_incremental.incomplete import Loandra


def _require_loandra():
    if not Loandra.is_available():
        pytest.skip("Loandra native binding is not available in this build.")


def test_loandra_basic_weighted_smoke():
    _require_loandra()
    s = Loandra(default_time_limit=4.0, time_limit_grace=0.5)
    s.add_clause([1])  # hard
    s.add_soft_unit(-1, 3)  # pay if x1 = true
    ok = s.solve()
    assert ok is True
    assert is_feasible(s.get_status())
    assert s.get_status() in (SolveStatus.INTERRUPTED_SAT, SolveStatus.OPTIMUM)
    assert s.get_cost() == 3
    assert s.val(1) == 1
    model = s.get_model()
    assert model is not None and 1 in model
    s.close()


def test_loandra_assumptions_emulated_by_hard_units():
    _require_loandra()
    s = Loandra(default_time_limit=4.0, time_limit_grace=0.5)
    s.add_clause([1, 2])
    s.add_soft_unit(-1, 5)
    s.add_soft_unit(-2, 7)
    ok = s.solve([1, -2])
    assert ok is True
    assert is_feasible(s.get_status())
    assert s.val(1) == 1
    assert s.val(2) == -1
    assert s.get_cost() == 5
    s.close()


def test_loandra_runs_its_own_algorithm_on_random_formulas():
    """Sparse variable numbers and weights exercise MaxPre's model reconstruction."""
    native = pytest.importorskip("hermax.core.loandra")
    from hermax.core.rc2 import RC2Reentrant

    rng = random.Random(3)
    for _ in range(40):
        pool = rng.sample(range(1, 30), 10)
        hard = [[v if rng.random() < 0.5 else -v for v in rng.sample(pool, 3)] for _ in range(20)]
        soft = [
            ([v if rng.random() < 0.5 else -v for v in rng.sample(pool, rng.randint(1, 2))], w)
            for w in rng.choices([1, 2, 9, 1000], k=8)
        ]
        solver, reference = native.Loandra(), RC2Reentrant()
        for _ in range(30):
            solver.newVar()
            reference.new_var()
        for clause in hard:
            solver.addClause(clause)
            reference.add_clause(clause)
        for clause, weight in soft:
            solver.addClause(clause, weight)
            reference.add_soft_relaxed(clause, weight, reference.new_var())
        assert bool(solver.solve()) is reference.solve()
        if is_feasible(reference.get_status()):
            model = {v if solver.getValue(v) else -v for v in range(1, 31)}
            assert all(model.intersection(clause) for clause in hard)
            cost = sum(weight for clause, weight in soft if not model.intersection(clause))
            assert cost == reference.get_cost()


@pytest.mark.skipif(sys.platform != "linux", reason="MALLOC_PERTURB_ is a glibc feature")
def test_loandra_does_not_depend_on_uninitialized_memory(monkeypatch):
    """MaxPre read its elimination limits before anything set them, and hung."""
    from hermax.core.rc2 import RC2Reentrant

    _require_loandra()
    monkeypatch.setenv("MALLOC_PERTURB_", "170")
    for seed in range(5):
        rng = random.Random(seed)
        solver, reference = Loandra(), RC2Reentrant()
        for s in (solver, reference):
            for _ in range(40):
                s.new_var()
        for _ in range(100):
            clause = [rng.choice((1, -1)) * v for v in rng.sample(range(1, 41), 3)]
            solver.add_clause(clause)
            reference.add_clause(clause)
        for _ in range(30):
            clause = [rng.choice((1, -1)) * v for v in rng.sample(range(1, 41), 2)]
            weight = rng.choice([1, 2, 9])
            solver.add_soft_relaxed(clause, weight, solver.new_var())
            reference.add_soft_relaxed(clause, weight, reference.new_var())
        try:
            assert reference.solve()
            assert solver.solve(time_limit=5)
            assert solver.get_status() == SolveStatus.OPTIMUM
            assert solver.get_cost() == reference.get_cost()
        finally:
            solver.close()
            reference.close()

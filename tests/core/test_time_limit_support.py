"""Time limits on uninterruptible SAT backends and untrusted UNSAT answers."""

import pytest

import hermax.core as core
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.model import Model
from hermax.portfolio import PortfolioSolver


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("name", ["cd15", "cd19", "lgl"])
def test_uninterruptible_backend_is_rejected_before_searching(name, incremental, monkeypatch):
    from pysat.solvers import Solver

    def search(*args, **kwargs):
        raise AssertionError("the search started")

    monkeypatch.setattr(Solver, "solve_limited", search)
    model = Model()
    model &= model.bool("a")
    with pytest.raises(NotImplementedError):
        model.solve(sat_solver_name=name, time_limit=5, incremental=incremental)


def test_interruptible_backend_still_accepts_a_limit():
    model = Model()
    a = model.bool("a")
    model &= a
    result = model.solve(sat_solver_name="g4", time_limit=5)
    assert result.status == "sat" and result[a]


def _infeasible():
    model = Model()
    a, b = model.bool("a"), model.bool("b")
    model &= a | b
    model &= ~a
    model &= ~b
    model.obj += a + 2 * b
    return model


@pytest.mark.skipif(not core.LoandraSolver.is_available(), reason="Loandra is not built")
def test_untrusted_unsat_is_unknown_rather_than_an_error():
    result = _infeasible().solve(solver=core.LoandraSolver, incremental=False, time_limit=30)
    assert result.status == "unknown"
    assert not result.ok


@pytest.mark.skipif(not core.LoandraSolver.is_available(), reason="Loandra is not built")
def test_complete_solver_in_the_same_portfolio_still_proves_unsat():
    solver = PortfolioSolver([core.LoandraSolver, core.RC2Reentrant], overall_time_limit_s=30)
    solver.add_clause([1])
    solver.add_clause([-1])
    assert not solver.solve()
    assert solver.get_status() == SolveStatus.UNSAT

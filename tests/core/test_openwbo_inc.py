import pytest

from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.non_incremental.incomplete import OpenWBOInc


@pytest.fixture
def solver():
    if not OpenWBOInc.is_available():
        pytest.skip("OpenWBOInc native module is not available in this build.")
    solver = OpenWBOInc()
    yield solver
    solver.close()


@pytest.mark.parametrize("weights", [(1, 1, 1, 1), (4, 9, 2, 5)])
def test_openwbo_inc_proves_the_optimum(solver, weights):
    for _ in range(3):
        solver.new_var()
    solver.add_clause([-1, -2])
    for clause, weight in zip(([1, 2], [3], [1, -3], [2, -3]), weights):
        solver.add_soft_relaxed(clause, weight, solver.new_var())
    assert solver.solve()
    assert solver.get_status() == SolveStatus.OPTIMUM
    assert solver.get_cost() == min(weights[1:])


def test_openwbo_inc_recognizes_unsatisfiable_formulas(solver):
    # Its default search ends with an encoding error on these.
    for clause in ([1, 2], [1, -2], [-1, 2], [-1, -2]):
        solver.add_clause(clause)
    solver.add_soft_unit(1, 3)
    assert not solver.solve()
    assert solver.get_status() == SolveStatus.UNSAT

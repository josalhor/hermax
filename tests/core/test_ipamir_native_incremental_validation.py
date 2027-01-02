import pytest

from hermax.core import urmaxsat_comp_py
from hermax.core.ipamir_native_incremental_base import NativeIncrementalSolverBase
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.core.uwrmaxsat_comp_py.urmaxsat_solver import UWrMaxSATCompSolver


class _NativeBackend:
    def __init__(self, *, fail_add=False, fail_soft=False, fail_new=False):
        self.fail_add = fail_add
        self.fail_soft = fail_soft
        self.fail_new = fail_new
        self.variables = []
        self.hard = []
        self.soft = []

    def new_var(self, var_id):
        if self.fail_new:
            raise RuntimeError("synthetic native variable failure")
        self.variables.append(var_id)

    def add_clause(self, clause):
        if self.fail_add:
            raise RuntimeError("synthetic native clause failure")
        self.hard.append(list(clause))

    def set_soft(self, lit, weight):
        if self.fail_soft:
            raise RuntimeError("synthetic native soft failure")
        self.soft.append((lit, weight))


class _NativeProbe(NativeIncrementalSolverBase):
    def __init__(self, backend):
        self.backend = backend
        super().__init__()

    def _backend_new_var(self, var_id):
        self.backend.new_var(var_id)

    def _backend_add_clause(self, clause):
        self.backend.add_clause(clause)

    def set_soft(self, lit, weight):
        self._require_open()
        normalized = self._normalize_lit(lit)
        normalized_weight = self._normalize_positive_weight(weight)
        self._ensure_var(abs(normalized))
        self.backend.set_soft(normalized, normalized_weight)
        self._record_soft(normalized, normalized_weight)

    def add_soft_unit(self, lit, weight):
        self.set_soft(lit, weight)

    def solve(self, assumptions=None, raise_on_abnormal=False, time_limit=None):
        raise NotImplementedError

    def get_status(self):
        return SolveStatus.UNKNOWN

    def get_cost(self):
        raise RuntimeError

    def val(self, lit):
        raise RuntimeError

    def get_model(self):
        raise RuntimeError

    def signature(self):
        return "native-probe"


@pytest.mark.parametrize("raw_literal", [1.5, True, "1"])
def test_native_solver_rejects_non_integer_clause_literals(raw_literal):
    solver = _NativeProbe(_NativeBackend())

    with pytest.raises((TypeError, ValueError)):
        solver.add_clause([raw_literal])


def test_native_clause_failure_does_not_leave_phantom_variables():
    backend = _NativeBackend(fail_add=True)
    solver = _NativeProbe(backend)

    with pytest.raises(RuntimeError, match="synthetic native clause failure"):
        solver.add_clause([3])

    assert solver.num_vars == 0


def test_native_soft_failure_does_not_leave_phantom_variables():
    backend = _NativeBackend(fail_soft=True)
    solver = _NativeProbe(backend)

    with pytest.raises(RuntimeError, match="synthetic native soft failure"):
        solver.set_soft(4, 2)

    assert solver.num_vars == 0
    assert solver._soft_by_lit == {}


def test_native_variable_allocation_failure_does_not_leave_phantom_variables():
    solver = _NativeProbe(_NativeBackend(fail_new=True))

    with pytest.raises(RuntimeError, match="synthetic native variable failure"):
        solver.new_var()

    assert solver.num_vars == 0


def test_native_solver_assumptions_do_not_extend_persistent_formula():
    solver = _NativeProbe(_NativeBackend())
    assert solver.num_vars == 0

    solver._normalize_assumptions([5])

    assert solver.num_vars == 0


def test_uwr_comp_zero_weight_rebuild_failure_is_atomic(monkeypatch):
    solver = UWrMaxSATCompSolver()
    solver.set_soft(-1, 7)
    backend = solver.solver

    def fail():
        raise RuntimeError("synthetic rebuild failure")

    with monkeypatch.context() as patch:
        patch.setattr(urmaxsat_comp_py, "UWrMaxSAT", fail)
        with pytest.raises(RuntimeError, match="synthetic rebuild failure"):
            solver.set_soft(-1, 0)

    assert solver._soft_by_lit == {-1: 7}
    assert solver.solver is backend
    solver.add_clause([1])
    assert solver.solve() and solver.get_cost() == 7
    solver.close()


def test_uwr_comp_objective_ignores_its_internal_soft_variable():
    """Hard-only formulas get a soft variable, whose number the user may take later."""
    solver = UWrMaxSATCompSolver()
    solver.add_clause([1])
    assert solver.solve() and solver.get_cost() == 0
    solver.add_clause([-2])
    solver.set_soft(-1, 3)
    assert solver.solve()
    assert solver.get_model() == [1, -2]
    assert solver.get_cost() == 3
    solver.close()


def test_uwr_comp_internal_soft_variable_avoids_assumptions():
    solver = UWrMaxSATCompSolver()
    solver.add_clause([1])
    assert solver.solve() and solver.get_cost() == 0
    solver.set_soft(-1, 5)
    # Variable 2 is new to the solver, and is the one it used internally.
    assert solver.solve(assumptions=[-2])
    assert solver.get_cost() == 5
    solver.close()

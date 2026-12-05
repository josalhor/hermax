"""Append-only native engines must implement IPAMIR via replay."""

import pytest

from hermax.core.loandra_py.loandra_solver import LoandraSolver
from hermax.core.openwbo_inc_py.openwbo_inc_solver import OpenWBOIncSolver
from hermax.core.tt_openwbo_inc_py.tt_openwbo_inc_solver import TTOpenWBOIncSolver
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.formula import WCNF
from hermax.incremental import CoreTrail
from hermax.non_incremental import RC2
from hermax.model import Model

NATIVE_ADAPTERS = [LoandraSolver, OpenWBOIncSolver, TTOpenWBOIncSolver]


def require(cls):
    if hasattr(cls, "is_available") and not cls.is_available():
        pytest.skip(f"{cls.__name__} unavailable")


@pytest.mark.parametrize("backend", NATIVE_ADAPTERS)
def test_replace_remove_and_replay_native_soft_weights(backend):
    require(backend)
    solver = backend()
    try:
        solver.add_clause([1])
        solver.set_soft(-1, 5)
        solver.set_soft(-1, 2)
        assert solver.solve()
        assert solver.get_cost() == 2
        solver.set_soft(-1, 3)
        assert solver.solve()
        assert solver.get_cost() == 3
        solver.set_soft(-1, 0)
        assert solver.solve()
        assert solver.get_cost() == 0
        assert not solver.solve(assumptions=[-1])
        assert solver.get_status() == SolveStatus.UNSAT
        assert solver.solve()
        assert solver.get_cost() == 0
    finally:
        solver.close()


@pytest.mark.parametrize("backend", [CoreTrail, RC2, *NATIVE_ADAPTERS])
def test_wcnf_constructor_preserves_additive_units(backend):
    require(backend)
    formula = WCNF()
    formula.append([1], weight=5)
    formula.append([1], weight=2)
    formula.append([-1], weight=4)
    solver = backend(formula)
    try:
        assert solver.solve()
        assert solver.val(1) == 1
        assert solver.get_cost() == 4
        solver.set_soft(1, 1)
        assert solver.solve()
        assert solver.val(1) == -1
        assert solver.get_cost() == 1
        assert formula.wght == [5, 2, 4]
    finally:
        solver.close()


@pytest.mark.parametrize("backend", NATIVE_ADAPTERS)
def test_model_duplicate_contributions_before_and_after_binding(backend):
    require(backend)
    m = Model()
    x = m.bool("x")
    m &= x
    with pytest.warns(FutureWarning):
        m.obj.add_soft(~x, 5)
    ref = m.obj.add(x, weight=2)
    try:
        assert m.solve(solver=backend).cost == 7
        m.obj.update(ref, weight=1)
        assert m.solve().cost == 6
        m.obj.update(ref, weight=0)
        assert m.solve().cost == 5
    finally:
        m.close_incremental()


@pytest.mark.parametrize("backend", NATIVE_ADAPTERS)
@pytest.mark.parametrize("unsat", [False, True])
def test_zero_variable_native_replay(backend, unsat):
    require(backend)
    solver = backend()
    try:
        if unsat:
            solver.add_clause([])
        assert solver.solve() is not unsat
        if not unsat:
            assert solver.get_model() == []
            assert solver.get_cost() == 0
    finally:
        solver.close()

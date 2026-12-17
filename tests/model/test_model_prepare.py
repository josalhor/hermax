"""Compilation and solver loading are independent from search."""

import pytest
from hermax.model import Model
from hermax.incremental import CoreTrail
from hermax.non_incremental import RC2
from hermax.core.ipamir_solver_interface import SolveStatus
from test_model_incremental_native import FakeIPSolver


class FlushProbe(FakeIPSolver):
    def __init__(self, formula=None):
        super().__init__(formula)
        self.flush_calls = 0
        self.solve_calls = 0

    def flush(self):
        self.flush_calls += 1

    def solve(self, *args, **kwargs):
        self.solve_calls += 1
        return super().solve(*args, **kwargs)


def test_compile_materializes_pending_without_binding():
    m = Model()
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) <= 3
    assert m._pending_pb_constraints
    x = m.int("x", 0, 7)
    pred = x.in_range(1, 5)
    assert m._pending_literal_defs
    assert m.compile() is None
    assert not m._pending_pb_constraints
    assert m._realized_literal_defs == set(m._pending_literal_defs)
    assert not m._inc_state.bound
    before = (list(m._hard), m._top_id())
    m.compile()
    assert before == (list(m._hard), m._top_id())
    assert m.solve(assumptions=[b for b in bits[:4]]).status == "unsat"
    assert m.solve(assumptions=[pred]).ok
    m.close_incremental()


def test_compile_after_binding_does_not_route_pending_clauses():
    m = Model()
    s = FlushProbe()
    m.prepare(solver=s)
    before = list(s.clauses)
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) <= 3
    assert m._pending_pb_constraints
    m.compile()
    assert not m._pending_pb_constraints
    assert s.clauses == before
    assert s.flush_calls == 1 and s.solve_calls == 0
    m.prepare()
    assert s.clauses == [list(row) for row in m._hard]
    assert s.flush_calls == 2 and s.solve_calls == 0
    before = list(s.clauses)
    m.prepare()
    assert s.clauses == before
    assert s.solve_calls == 0
    m.solve()
    assert s.solve_calls == 1
    m.close_incremental()


def test_compile_reserves_assumptions_but_does_not_post_them():
    m = Model()
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) <= 3
    m.compile(assumptions=[100])
    assert m._top_id() >= 100
    assert all(abs(lit) <= 8 or abs(lit) > 100 for row in m._hard for lit in row)
    m.prepare(assumptions=[100])
    assert m.solve(assumptions=[-100]).ok
    assert m.solve(assumptions=[100]).ok
    m.close_incremental()


def test_prepare_sat_reuses_binding_and_rejects_reconfiguration():
    m = Model()
    a = m.bool("a")
    m.prepare(sat_solver_name="m22")
    first = m._inc_state.sat_solver
    m.prepare()
    assert m._inc_state.sat_solver is first
    with pytest.raises(ValueError, match="close_incremental"):
        m.prepare(sat_solver_name="g4")
    assert m.solve(assumptions=[a]).ok
    m &= ~a
    m.prepare()
    assert m.solve(assumptions=[a]).status == "unsat"
    m.close_incremental()
    m.prepare(sat_solver_name="g4")
    assert m._inc_state.sat_solver is not first
    m.close_incremental()


@pytest.mark.parametrize("solver", [CoreTrail, RC2])
def test_prepared_maxsat_reuses_solver_and_preserves_objective(solver):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= a | b
    handle = m.obj.add(2 * a)
    m.obj += 3 * b
    m.prepare(solver=solver)
    s = m._inc_state.ip_solver
    assert s.get_status() == SolveStatus.UNKNOWN
    m.prepare(solver=solver)
    assert m._inc_state.ip_solver is s
    assert s.get_status() == SolveStatus.UNKNOWN
    r = m.solve()
    assert r.proven and r.cost == 2
    m.prepare()
    assert s.get_status() == SolveStatus.OPTIMUM
    m.obj.update(handle, weight=5)
    m.prepare()
    assert m.solve().cost == 3
    m &= ~b
    m.prepare()
    assert m.solve().cost == 10
    m.close_incremental()


def test_prepare_explicit_maxsat_for_hard_only_and_conflicting_selection():
    m = Model()
    a = m.bool("a")
    m &= a
    m.prepare(maxsat_backend="rc2")
    first = m._inc_state.ip_solver
    assert isinstance(first, RC2)
    with pytest.raises(ValueError, match="close_incremental"):
        m.prepare(solver=CoreTrail)
    with pytest.raises(ValueError, match="Cannot prepare SAT"):
        m.prepare(backend="sat")
    assert m._inc_state.ip_solver is first
    assert m.solve().ok
    m.close_incremental()


def test_prepare_sat_upgrade_and_strict_rejection():
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m.prepare()
    first = m._inc_state.sat_solver
    m &= a | b
    m.obj += a + b
    with pytest.raises(ValueError, match="upgrade"):
        m.prepare(sat_upgrade="error")
    assert m._inc_state.sat_solver is first
    m.prepare()
    assert m._inc_state.mode == "maxsat"
    assert m.solve().cost == 1
    m.close_incremental()


def test_prepare_rejects_tiers_but_compile_supports_them():
    m = Model()
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) >= 3
    m.tier_obj.add(bits[0], tier=0)
    m.tier_obj.add(bits[1], tier=1)
    with pytest.raises(NotImplementedError, match="tiered"):
        m.prepare()
    assert m._pending_pb_constraints
    m.compile()
    assert not m._pending_pb_constraints
    assert not m._inc_state.bound
    assert m.solve().ok


def test_invalid_prepare_does_not_compile_or_bind():
    m = Model()
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) <= 3
    for kwargs in (
        {"backend": "bad"},
        {"sat_upgrade": "bad"},
        {"backend": "sat", "solver": CoreTrail},
        {"maxsat_backend": "bad"},
        {"assumptions": [True]},
    ):
        with pytest.raises((ValueError, TypeError)):
            m.prepare(**kwargs)
        assert not m._inc_state.bound
        assert m._pending_pb_constraints


def test_bound_solver_is_read_only_without_compilation():
    m = Model()
    bits = [m.bool() for _ in range(8)]
    m &= sum(bits) <= 3
    assert m._pending_pb_constraints
    before = (m._top_id(), len(m._hard), len(m._pending_pb_constraints))
    assert m.bound_solver is None
    with pytest.raises(AttributeError):
        m.bound_solver = None
    assert before == (m._top_id(), len(m._hard), len(m._pending_pb_constraints))
    m.compile()
    assert m.bound_solver is None
    assert m.solve(incremental=False).ok
    assert m.bound_solver is None


def test_bound_solver_sat_core_upgrade_and_close():
    from pysat.solvers import Solver

    m = Model()
    a = m.bool("a")
    m &= ~a
    try:
        m.prepare(backend="sat", sat_solver_name="g4")
        sat = m.bound_solver
        assert isinstance(sat, Solver)
        assert m.solve(assumptions=[a]).status == "unsat"
        assert sat.get_core() == [a.id]
        assert m.bound_solver is sat
        m.obj += a
        with pytest.raises(ValueError, match="upgrade"):
            m.prepare(sat_upgrade="error")
        assert m.bound_solver is sat
        ip = FlushProbe()
        m.prepare(solver=ip)
        assert m.bound_solver is ip
        assert m.bound_solver is not sat
        before = (ip.flush_calls, ip.solve_calls, len(ip.clauses))
        assert m.bound_solver is ip
        assert before == (ip.flush_calls, ip.solve_calls, len(ip.clauses))
        m.close_incremental()
        assert m.bound_solver is None
        m.prepare(backend="maxsat", solver=FlushProbe)
        assert isinstance(m.bound_solver, FlushProbe)
        assert m.bound_solver is not ip
    finally:
        m.close_incremental()
    assert m.bound_solver is None


def test_bound_solver_returns_portfolio_itself():
    from hermax.portfolio import PortfolioSolver

    m = Model()
    portfolio = PortfolioSolver([RC2], max_workers=1)
    try:
        m.prepare(solver=portfolio)
        assert m.bound_solver is portfolio
        m.close_incremental()
        assert m.bound_solver is None
    finally:
        m.close_incremental()
        portfolio.close()


def test_incremental_solves_only_plan_new_pending_constraints(monkeypatch):
    from hermax.model.compilation.presolve.planner import Facts

    original = Facts.plan
    calls = []

    def plan(self, entries, *args, **kwargs):
        calls.append(len(entries))
        return original(self, entries, *args, **kwargs)

    monkeypatch.setattr(Facts, "plan", plan)
    m = Model()
    x, y = m.int("x", 0, 8), m.int("y", 0, 8)
    m &= x + y == 8
    m.prepare()
    count = len(calls)
    assert count > 0
    try:
        for i in range(9):
            assert m.solve(assumptions=[x == i]).ok
        assert len(calls) == count
        m &= x + 2 * y <= 10
        assert m.solve().ok
        assert len(calls) > count
        count = len(calls)
        assert not m.solve(assumptions=[x == 0]).ok
        assert m.solve(assumptions=[x == 8]).ok
        assert len(calls) == count
    finally:
        m.close_incremental()

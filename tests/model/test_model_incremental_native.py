from __future__ import annotations

from typing import Optional, List

import pytest

from hermax.model import Model, SoftRef
from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus


class FakeIPSolver(IPAMIRSolver):
    """Minimal IPAMIR-compatible fake for routing tests."""

    def __init__(self, formula=None):
        super().__init__()
        self.clauses: list[list[int]] = []
        self.soft_updates: list[tuple[int, int]] = []
        self.soft_relaxed: list[tuple[list[int], int, int]] = []
        self.soft_map: dict[int, int] = {}
        self._status = SolveStatus.UNKNOWN
        self._nv = 0
        self.last_assumptions: list[int] = []
        self.last_raise_on_abnormal = False
        if formula is not None:
            self._nv = max(self._nv, int(getattr(formula, "nv", 0)))

    def add_clause(self, clause: list[int]) -> None:
        self.clauses.append(list(clause))
        for l in clause:
            self._nv = max(self._nv, abs(int(l)))

    def set_soft(self, lit: int, weight: int) -> None:
        self.soft_map[int(lit)] = int(weight)
        self.soft_updates.append((int(lit), int(weight)))

    def add_soft_unit(self, lit: int, weight: int) -> None:
        self.set_soft(int(lit), int(weight))

    def add_soft_relaxed(self, clause: list[int], weight: int, relaxation_lit: int) -> None:
        self.soft_relaxed.append((list(clause), int(weight), int(relaxation_lit)))
        self.set_soft(-int(relaxation_lit), int(weight))

    def solve(
        self,
        assumptions: Optional[List[int]] = None,
        raise_on_abnormal: bool = False,
        time_limit=None,
    ) -> bool:
        self.last_assumptions = list(assumptions or [])
        self.last_raise_on_abnormal = bool(raise_on_abnormal)
        self._status = SolveStatus.OPTIMUM
        return True

    def get_status(self) -> SolveStatus:
        return self._status

    def get_cost(self) -> int:
        return 0

    def val(self, lit: int) -> int:
        return 1

    def get_model(self) -> Optional[List[int]]:
        return list(range(1, self._nv + 1))

    def signature(self) -> str:
        return "fakeip"

    def close(self) -> None:
        return None

    def new_var(self) -> int:
        self._nv += 1
        return self._nv


def test_incremental_sat_assumptions_and_streamed_hard_updates():
    m = Model()
    a = m.bool("a")

    r1 = m.solve(incremental=True, backend="auto", assumptions=[a.id])
    assert r1.ok

    # Add hard clause after first solve; should be routed to bound SAT backend.
    m &= ~a

    r2 = m.solve(incremental=True, backend="auto", assumptions=[a.id])
    assert r2.status == "unsat"


def test_incremental_sat_routes_int_set_algebra_clauses_after_bind():
    m = Model()
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    s1 = m.int_set("s1", values=[1])
    s2 = m.int_set("s2", values=[1])
    u = s1 | s2

    m &= s1 == []
    m &= s2 == []
    m &= u == [1]

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_new_intvar_domain_clauses_before_solve():
    m = Model()
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    x = m.int("x", 0, 2)
    m &= x == 2
    m &= x < 1

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_interval_identity_clauses_before_solve():
    m = Model()
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    i1 = m.interval("i1", start=0, duration=2, end=4)
    i2 = m.interval("i2", start=0, duration=2, end=4)
    m &= i1.start == 2
    m &= i2.start == 1
    m &= i1.no_overlap(i2)

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_aggregate_clauses_before_solve():
    m = Model()
    x = m.int("x", 0, 5)
    y = m.int("y", 0, 5)
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    z = m.max([x, y], name="z")
    m &= x == 1
    m &= y == 4
    m &= z == 1

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_sum_var_clauses_before_solve():
    m = Model()
    x = m.int("x", 0, 5)
    y = m.int("y", 0, 5)
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    s = m.sum_var([x, y], name="s")
    m &= x == 2
    m &= y == 3
    m &= s == 4

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_one_sided_bound_clauses_before_solve():
    m = Model()
    x = m.int("x", 0, 5)
    y = m.int("y", 0, 5)
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    z = m.upper_bound([x, y], name="z")
    m &= x == 1
    m &= y == 4
    m &= z == 0

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_sat_routes_post_bind_matrix_declarations_before_solve():
    m = Model()
    a = m.bool("a")
    m &= a
    r1 = m.solve(incremental=True, backend="sat")
    assert r1.ok

    mat = m.int_matrix("m", rows=1, cols=1, lb=0, ub=2)
    m &= mat[0, 0] == 2
    m &= mat[0, 0] < 1

    r2 = m.solve(incremental=True, backend="sat")
    assert r2.status == "unsat"


def test_incremental_maxsat_routes_new_hard_clauses_before_solve():
    m = Model()
    a = m.bool("a")
    m.obj += ~a
    s = FakeIPSolver()
    r1 = m.solve(incremental=True, backend="maxsat", solver=s)
    assert r1.ok

    x = m.int("x", 0, 2)
    m &= x == 2
    m &= x < 1

    r2 = m.solve(incremental=True, backend="maxsat")
    assert r2.status == "optimum"
    # The lazy planner can discover the contradiction without allocating
    # or referring to the original ladder. Check what the backend received.
    from pysat.solvers import Solver
    with Solver(bootstrap_with=s.clauses) as checker:
        assert not checker.solve()


def test_incremental_sat_lock_upgrades_backend_by_default():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="auto")
    assert m._inc_state.mode == "sat"

    m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver)
    assert m._inc_state.mode == "maxsat"


def test_incremental_sat_lock_can_reject_backend_change_in_strict_mode():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="auto")
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver, sat_upgrade="error")


def test_incremental_maxsat_routes_updates_realtime_and_keeps_solver_instance():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a | b
    m.obj += 3 * ~a

    s = FakeIPSolver()
    r1 = m.solve(incremental=True, backend="maxsat", solver=s)
    assert r1.ok
    hard0 = len(s.clauses)
    soft0 = len(s.soft_updates)

    # Realtime routing after lock.
    m &= ~b
    m.obj += 2 * b

    r2 = m.solve(incremental=True, backend="maxsat")
    assert r2.ok
    assert len(s.clauses) > hard0
    assert len(s.soft_updates) > soft0


def test_incremental_maxsat_update_soft_weight_tracked_id_calls_set_soft():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(~a, 5)
    assert isinstance(ref, SoftRef)

    s = FakeIPSolver()
    m.solve(incremental=True, backend="maxsat", solver=s)
    before = len(s.soft_updates)

    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 9)

    assert len(s.soft_updates) == before + 1
    assert any(w == 9 for _lit, w in s.soft_updates)


def test_incremental_maxsat_nonunit_soft_update_then_hard_clause_has_correct_cost():
    """A replay backend must not retain the pre-update copy of a soft clause."""
    m = Model()
    a, b, c, d = (m.bool(name) for name in "abcd")

    m &= b
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        first = m.obj.add_soft(d | ~b, 1)
    penalty_satisfied = m.bool()
    m &= (a | ~c).iff(penalty_satisfied)
    m.obj += 3 * ~penalty_satisfied
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        third = m.obj.add_soft(~d | ~c | b, 2)
    assert m.solve(incremental=True, backend="maxsat").ok

    m.obj.update(first, weight=5)
    m.obj.update(third, weight=3)
    penalty_satisfied = m.bool()
    m &= (~d | a | ~b).iff(penalty_satisfied)
    m.obj += 5 * ~penalty_satisfied
    m &= c
    m &= ~d

    result = m.solve(incremental=True, backend="maxsat")
    assert result.status == "optimum"
    assert result.cost == 5


def test_incremental_maxsat_reserves_new_vars_before_soft_relaxation():
    """A post-bind non-unit soft clause must not reuse an original variable ID."""
    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    # Bind while only ``a`` is present in the backend formula.  ``b`` exists
    # in the model but has not yet been routed to the backend.
    m.obj.add(a, weight=1)
    first = m.solve(incremental=True, backend="maxsat")
    assert first.ok

    # The hard clauses force ``a | b`` to be false.  The first objective
    # prefers ``a=False`` and therefore costs zero; the correct optimum is 5.
    penalty_satisfied = m.bool()
    m &= (a | b).iff(penalty_satisfied)
    m.obj += 5 * ~penalty_satisfied
    m &= ~a
    m &= ~b

    result = m.solve(incremental=True, backend="maxsat")

    assert result.ok
    assert result.cost == 5


def test_incremental_maxsat_new_model_var_after_bind_skips_backend_aux_ids():
    """Model variables created after binding must not collide with auxiliaries."""
    m = Model()
    a = m.bool("a")
    m.obj.add(a, weight=1)
    assert m.solve(incremental=True, backend="maxsat").ok

    b = m.bool("b")
    penalty_satisfied = m.bool()
    m &= (a | b).iff(penalty_satisfied)
    m.obj += 5 * ~penalty_satisfied
    m &= ~a
    m &= ~b

    result = m.solve(incremental=True, backend="maxsat")

    assert result.ok
    assert result.cost == 5


def test_incremental_sat_to_maxsat_after_bind_upgrades_by_default():
    m = Model()
    a = m.bool("a")

    m.solve(incremental=True, backend="auto")  # bind SAT
    m.obj += 4 * ~a

    m.solve(incremental=True, backend="auto", solver=FakeIPSolver)
    assert m._inc_state.mode == "maxsat"


def test_incremental_sat_to_maxsat_after_bind_can_fail_in_strict_mode():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="auto")  # bind SAT
    m.obj += 4 * ~a
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="auto", solver=FakeIPSolver, sat_upgrade="error")


def test_incremental_invalid_backend_raises():
    m = Model()
    m.bool("a")
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="weird")


def test_incremental_maxsat_without_solver_uses_default_rc2():
    m = Model()
    a = m.bool("a")
    m.obj += ~a
    r = m.solve(incremental=True, backend="maxsat", solver=None)
    assert r.status in {"optimum", "sat", "unsat", "unknown", "interrupted", "interrupted_sat"}
    assert m._inc_state.mode == "maxsat"


def test_incremental_solver_factory_must_return_ipamir():
    m = Model()
    a = m.bool("a")
    m.obj += ~a

    def _bad_factory(*args, **kwargs):
        return object()

    with pytest.raises(TypeError):
        m.solve(incremental=True, backend="maxsat", solver=_bad_factory)


def test_incremental_backend_switch_maxsat_to_sat_rejected():
    m = Model()
    a = m.bool("a")
    m.obj += ~a
    m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver)
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="sat")


def test_incremental_backend_switch_sat_to_maxsat_without_soft_upgrades_by_default():
    m = Model()
    m.bool("a")
    m.solve(incremental=True, backend="sat")
    m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver)
    assert m._inc_state.mode == "maxsat"


def test_incremental_backend_switch_sat_to_maxsat_without_soft_can_fail_in_strict_mode():
    m = Model()
    m.bool("a")
    m.solve(incremental=True, backend="sat")
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver, sat_upgrade="error")


def test_incremental_sat_backend_rejected_when_soft_exists():
    m = Model()
    a = m.bool("a")
    m.obj += ~a
    with pytest.raises(ValueError):
        m.solve(incremental=True, backend="sat")


def test_incremental_bound_mode_persists_even_without_flag():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="sat")
    assert m._inc_state.mode == "sat"
    m &= ~a
    r = m.solve(assumptions=[a.id])
    assert r.status == "unsat"


def test_close_incremental_unbinds_and_allows_rebind():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="sat")
    assert m._inc_state.mode == "sat"
    m.close_incremental()
    assert m._inc_state.mode is None
    m.obj += ~a
    m.solve(incremental=True, backend="maxsat", solver=FakeIPSolver)
    assert m._inc_state.mode == "maxsat"


def test_incremental_maxsat_assumptions_and_raise_on_abnormal_passthrough():
    m = Model()
    a = m.bool("a")
    m.obj += a
    s = FakeIPSolver()
    m.solve(
        incremental=True, backend="maxsat", solver=s, assumptions=[a.id], raise_on_abnormal=True
    )
    assert s.last_assumptions == [a.id]
    assert s.last_raise_on_abnormal is True


def test_incremental_soft_update_rejects_non_softref_target():
    m = Model()
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(9999, 3)


def test_incremental_soft_update_while_sat_bound_raises():
    m = Model()
    a = m.bool("a")
    m.solve(incremental=True, backend="sat")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(~a, 2)
    with pytest.raises(ValueError):
        m.obj.update(ref, weight=5)


def test_incremental_routes_preexisting_soft_when_binding_maxsat():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref1 = m.obj.add_soft(a, 2)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref2 = m.obj.add_soft(a | b, 4)
    s = FakeIPSolver()
    m.solve(incremental=True, backend="maxsat", solver=s)
    assert 0 < ref1.group_id < ref2.group_id < m._next_soft_group_id
    assert ref1.soft_ids and ref2.soft_ids
    assert all(m._soft_store.contains(sid) for ref in (ref1, ref2) for sid in ref.soft_ids)
    assert len(s.soft_updates) >= 2
    assert len(s.soft_relaxed) >= 1


def test_incremental_routes_new_soft_after_maxsat_bind():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    s = FakeIPSolver()
    m.solve(incremental=True, backend="maxsat", solver=s)
    before_soft = len(s.soft_updates)
    penalty_satisfied = m.bool()
    m &= (a | b).iff(penalty_satisfied)
    m.obj += 7 * ~penalty_satisfied
    assert len(s.soft_updates) == before_soft + 1
    assert s.soft_updates[-1][1] == 7


def test_incremental_update_soft_weight_after_relaxed_mapping():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a | b, 6)
    s = FakeIPSolver()
    m.solve(incremental=True, backend="maxsat", solver=s)
    m.obj.update(ref, weight=11)
    assert s.soft_updates[-1][1] == 11


def test_incremental_sat_assumptions_empty_defaults_ok():
    m = Model()
    a = m.bool("a")
    m &= a
    r = m.solve(incremental=True, backend="sat")
    assert r.ok


@pytest.mark.parametrize("backend", ["auto", "sat"])
def test_incremental_sat_backends_bind_sat_mode(backend):
    m = Model()
    m.bool("a")
    m.solve(incremental=True, backend=backend)
    assert m._inc_state.mode == "sat"


@pytest.mark.parametrize("backend", ["auto", "maxsat"])
def test_incremental_soft_model_binds_maxsat_mode(backend):
    m = Model()
    a = m.bool("a")
    m.obj += ~a
    m.solve(incremental=True, backend=backend, solver=FakeIPSolver)
    assert m._inc_state.mode == "maxsat"


def test_incremental_default_is_on_without_passing_incremental_flag():
    m = Model()
    m.bool("a")
    m.solve(backend="auto")
    assert m._inc_state.mode == "sat"


def test_assumptions_accept_literals_and_terms_in_sat_mode():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a | b
    r = m.solve(assumptions=[~a, 1 * b])
    assert r.ok


def test_assumptions_accept_terms_in_maxsat_mode_and_are_forwarded():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    penalty_satisfied = m.bool()
    m &= (a | b).iff(penalty_satisfied)
    m.obj += 2 * ~penalty_satisfied
    s = FakeIPSolver()
    m.solve(backend="maxsat", solver=s, assumptions=[1 * a, -1 * b])
    assert s.last_assumptions == [a.id, -b.id]


def test_assumption_term_requires_unit_coefficient():
    m = Model()
    a = m.bool("a")
    with pytest.raises(TypeError):
        m.solve(assumptions=[2 * a])


def test_assumption_zero_int_rejected():
    m = Model()
    m.bool("a")
    with pytest.raises(ValueError):
        m.solve(assumptions=[0])


def test_assumption_bool_rejected():
    m = Model()
    m.bool("a")
    with pytest.raises(TypeError):
        m.solve(assumptions=[True])


def test_assumption_cross_model_literal_rejected():
    m1 = Model()
    m2 = Model()
    a1 = m1.bool("a")
    m2.bool("b")
    with pytest.raises(ValueError):
        m2.solve(assumptions=[a1])


def test_update_soft_weight_by_softref_updates_all_members():
    m = Model()
    x = m.int("x", 0, 4)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft((x >= 1) & (x <= 3), 3)
    assert len(ref.soft_ids) == 1
    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 9)
    for sid in ref.soft_ids:
        idx = m._soft_id_to_index[sid]
        assert m._soft[idx][0] == 9


def test_update_soft_weight_invalid_target_type_raises():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 1)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(object(), 2)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(123456, 2)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref.soft_ids[0], 2)


def test_update_soft_weight_rejects_non_positive_values():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 1)
    with pytest.raises(ValueError):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref, 0)
    with pytest.raises(ValueError):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref, -1)


def test_incremental_bound_sat_upgrades_when_soft_added_even_with_backend_sat():
    m = Model()
    a = m.bool("a")
    m.solve(backend="sat")
    m.obj += ~a
    m.solve(backend="sat")
    assert m._inc_state.mode == "maxsat"


def test_incremental_bound_sat_can_fail_on_upgrade_in_strict_mode():
    m = Model()
    a = m.bool("a")
    m.solve(backend="sat")
    m.obj += ~a
    with pytest.raises(ValueError):
        m.solve(backend="sat", sat_upgrade="error")


def test_incremental_maxsat_soft_weight_group_update_pushes_all_to_solver():
    m = Model()
    x = m.int("x", 0, 5)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft((x >= 2) & (x <= 4), 2)
    s = FakeIPSolver()
    m.solve(backend="maxsat", solver=s)
    before = len(s.soft_updates)
    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 11)
    assert len(s.soft_updates) >= before + len(ref.soft_ids)


def test_incremental_assumptions_mixed_int_literal_term_sat():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a | b
    r = m.solve(assumptions=[a.id, ~b, 1 * a])
    assert r.ok


def test_incremental_sat_upgrade_parameter_validation():
    m = Model()
    m.bool("a")
    with pytest.raises(ValueError):
        m.solve(sat_upgrade="invalid-mode")

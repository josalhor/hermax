from __future__ import annotations

from typing import Optional

import pytest

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus
from hermax.model import Model, sum_expr
from hermax.model.objective.soft_store import SoftConstraintStore


def test_soft_activity_count_tracks_weight_transitions():
    store = SoftConstraintStore()
    a = store.append(0, [1])
    b = store.append(2, [-1])
    assert store.has_active
    store.set_weight(b, 0)
    assert not store.has_active
    store.set_weight(a, 0.25)
    assert store.has_active
    store.set_weight(a, 3)
    store.set_weight(b, 7)
    store.set_weight(a, 0)
    assert store.has_active
    store.set_weight(b, 0)
    assert not store.has_active
    store.check_invariants()


def test_tier_add_after_clear_does_not_scan_disabled_soft_history():
    class NoIteration(list):
        def __iter__(self):
            raise AssertionError("scanned disabled soft rows")

    m = Model()
    flags = m.bool_vector("f", 1000)
    m.obj.set(sum_expr(flags))
    m.obj.clear()
    m._soft_store.check_invariants()
    m._soft_store.rows = NoIteration(m._soft_store.rows)
    try:
        m.tier_obj.add(flags[0], weight=3)
        m.tier_obj.add(flags[1], weight=2)
    finally:
        m._soft_store.rows = m._soft_store.rows[:]
    m &= flags[0]
    m &= flags[1]
    result = m.solve()
    assert result.tier_costs == [5]
    m.close_incremental()


def test_sparse_soft_index_preserves_order_and_reactivation():
    store = SoftConstraintStore()
    ids = [store.append(1, [i]) for i in range(1, 21)]
    assert list(store.active_ids()) == ids
    assert store._active_ids is None
    for sid in ids[:-2]:
        store.set_weight(sid, 0)
    assert list(store.active_ids()) == ids[-2:]
    store.set_weight(ids[0], 3)
    store.set_weight(ids[-1], 0)
    new_id = store.append(2, [21])
    assert list(store.active_ids()) == [ids[0], ids[-2], new_id]
    store.check_invariants()
    for sid in ids:
        store.set_weight(sid, 1)
    assert list(store.active_ids()) == [*ids, new_id]
    assert store._active_ids is None
    store.check_invariants()


def test_sparse_objective_replacement_skips_disabled_history():
    class NoHistoryScan(list):
        def __iter__(self):
            raise AssertionError("scanned historical soft rows")

    m = Model()
    flags = m.bool_vector("f", 1000)
    m.obj.set(sum_expr(flags))
    m.obj.clear()
    m.obj.set(flags[0])
    # The first sparse query builds the index. Subsequent replacements and
    # clears should touch only active rows, including reactivated old IDs.
    assert list(m._soft_store.active_ids()) == [1]
    m._soft_store.rows = NoHistoryScan(m._soft_store.rows)
    try:
        m.obj.set(3 * flags[1])
        m.obj.clear()
        m.obj.set(5 * flags[0])
        m.obj.clear()
        m.obj.set(5 * flags[0])
        m.obj.set(5 * flags[0])
    finally:
        m._soft_store.rows = m._soft_store.rows[:]
    m._soft_store.check_invariants()
    m &= flags[0]
    m &= flags[1]
    assert m.solve().cost == 5
    m.close_incremental()


class _FakeIP(IPAMIRSolver):
    def __init__(self, formula=None, *args, **kwargs):
        super().__init__(formula, *args, **kwargs)
        self._status = SolveStatus.OPTIMUM
        self._model = [1]
        self._cost = 0
        self.soft_updates: list[tuple[int, int]] = []
        self.hard: list[list[int]] = []

    def add_clause(self, clause):
        self.hard.append(list(clause))

    def set_soft(self, lit: int, weight: int) -> None:
        self.soft_updates.append((int(lit), int(weight)))

    def add_soft_unit(self, lit: int, weight: int) -> None:
        self.set_soft(lit, weight)

    def solve(
        self,
        assumptions: Optional[list[int]] = None,
        raise_on_abnormal: bool = False,
        time_limit=None,
    ) -> bool:
        return True

    def get_status(self) -> SolveStatus:
        return self._status

    def get_cost(self) -> int:
        return self._cost

    def val(self, lit: int) -> int:
        return 1 if lit in self._model else -1

    def get_model(self):
        return list(self._model)

    def signature(self) -> str:
        return "fakeip"

    def close(self) -> None:
        return None


def _soft_weights(m: Model):
    return [w for w, _ in m._soft]


def test_obj_assignment_sets_soft_expression_not_accumulate():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj = a
    first_n = len(m._soft)
    m.obj = b
    assert len(m._soft) >= first_n
    # only one active objective unit should remain
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_assignment_sugar_equals_set():
    m = Model()
    a = m.bool("a")
    m.obj = a
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_clear_disables_all_objective_terms():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj = a + b
    assert sum(1 for w, _ in m._soft if w > 0) == 2
    m.obj.clear()
    assert sum(1 for w, _ in m._soft if w > 0) == 0


def test_obj_clear_resets_objective_constant():
    m = Model()
    x = m.int("x", 3, 7)
    m.obj = x
    assert x._encoding_pending
    m.compile()
    # Positive constants are lowered natively through a soft unit on __false.
    assert m._objective_constant == 0
    assert "__false" in m._registry
    m.obj.clear()
    assert m._objective_constant == 0


def test_obj_clear_resets_negative_offset_and_replacement_starts_clean():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m.obj = a - 3
    assert m._objective_constant == -3
    assert sum(1 for w, _ in m._soft if w > 0) == 1

    m.obj.clear()
    assert m._objective_constant == 0
    assert sum(1 for w, _ in m._soft if w > 0) == 0

    m.obj = b
    r = _soft_weights(m)
    assert r.count(1) >= 1
    solved = m.solve()
    assert solved.ok
    assert solved.cost == 0
    assert solved[b] is False


@pytest.mark.parametrize("incremental", [True, False])
@pytest.mark.parametrize("weight", [3, 1.75, 0.75])
def test_constant_negative_objective_is_reported_on_sat_path(incremental, weight):
    m = Model()
    x = m.bool("x")
    m &= x
    m.obj.add(-1, weight=weight)

    result = m.solve(incremental=incremental)

    assert result.ok
    assert result.status == "optimum"
    assert result.cost == -weight
    assert result[x] is True


def test_obj_set_keeps_small_replacement_weight_in_live_solver():
    m = Model()
    x = m.bool("x")
    m &= x
    m.obj.set(x, weight=1e16)
    assert m.solve().cost == 1e16

    m.obj.set(x, weight=1)

    assert m.solve().cost == 1


def test_obj_iadd_still_additive():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj += a
    m.obj += b
    assert sum(1 for w, _ in m._soft if w > 0) == 2


def test_weighted_obj_iadd_is_additive():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj += 2 * a
    m.obj += 3 * b
    active = [w for w, _ in m._soft if w > 0]
    assert sorted(active) == [2, 3]


def test_obj_set_replaces_after_iadd():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj += a
    assert sum(1 for w, _ in m._soft if w > 0) == 1
    m.obj = b
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_set_literal_negation():
    m = Model()
    a = m.bool("a")
    m.obj = ~a
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_set_pbexpr_mixed_coeffs():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj = 3 * a - 2 * b + 7
    # two variable terms + one native constant soft term (__false)
    assert sum(1 for w, _ in m._soft if w > 0) == 3
    assert m._objective_constant == 0


def test_obj_set_intvar_supported():
    m = Model()
    x = m.int("x", 0, 5)
    m.obj = x
    assert x._encoding_pending and not m._soft
    m.compile()
    assert sum(1 for w, _ in m._soft if w > 0) == len(x._threshold_lits)


def test_obj_set_lazy_expr_supported():
    m = Model()
    x = m.int("x", 0, 9)
    m.obj = x // 3
    assert x._encoding_pending
    m.compile()
    assert sum(1 for w, _ in m._soft if w > 0) > 0


def test_obj_set_rejects_pbconstraint_for_now():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.raises(TypeError):
        m.obj = a + b <= 1


def test_obj_property_setter_does_not_break_iadd_rebinding_path():
    m = Model()
    a = m.bool("a")
    m.obj += a
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_diff_updates_incremental_solver_add_change_remove():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    s = _FakeIP()
    m.solve(backend="maxsat", solver=s)
    m.obj = a + b
    m.obj = 3 * a
    # expected: b removed with weight 0 and a updated to 3
    assert any(w == 0 for _lit, w in s.soft_updates)
    assert any(w == 3 for _lit, w in s.soft_updates)


def test_obj_clear_pushes_zero_updates_incremental():
    m = Model()
    a = m.bool("a")
    s = _FakeIP()
    m.solve(backend="maxsat", solver=s)
    m.obj = a
    s.soft_updates.clear()
    m.obj.clear()
    assert s.soft_updates and all(w == 0 for _l, w in s.soft_updates)


def test_obj_set_weight_parameter():
    m = Model()
    a = m.bool("a")
    m.obj.set(a, weight=5)
    assert _soft_weights(m).count(5) >= 1


def test_obj_iadd_literal_uses_linear_objective_semantics():
    m = Model()
    b = m.bool("b")

    m.obj += ~b

    result = m.solve(incremental=False)

    # Minimizing ~b selects b=True. Treating ~b as a soft clause would select
    # b=False instead, which is a different objective.
    assert result.ok
    assert result[b] is True
    assert result.cost == 0


def test_obj_iadd_intvar_supports_negative_domain_offsets():
    m = Model()
    x = m.int("x", lb=-2, ub=2)

    m.obj += x
    result = m.solve(incremental=False)

    assert result.ok
    assert result[x] == -2
    assert result.cost == -2


def test_obj_set_zero_clears_cost_and_negative_weight_is_rejected():
    m = Model()
    a = m.bool("a")
    m.obj.set(a, weight=0)
    assert m.solve().cost is None  # No objective remains after the zero-weight replacement.
    with pytest.raises(ValueError):
        m.obj.set(a, weight=-1)


def test_obj_clear_idempotent():
    m = Model()
    m.obj.clear()
    m.obj.clear()
    assert sum(1 for w, _ in m._soft if w > 0) == 0


def test_obj_set_then_weighted_iadd_accumulates_after_set():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m.obj = a
    m.obj += 4 * b
    assert sum(1 for w, _ in m._soft if w > 0) == 2


def test_obj_replace_from_int_to_literal_removes_old_terms():
    m = Model()
    x = m.int("x", 0, 4)
    a = m.bool("a")
    m.obj = x
    m.compile()
    before_active = sum(1 for w, _ in m._soft if w > 0)
    assert before_active == len(x._threshold_lits)
    m.obj = a
    assert sum(1 for w, _ in m._soft if w > 0) == 1


def test_obj_set_tracks_constant_delta_on_replace():
    m = Model()
    a = m.bool("a")
    m.obj = a + 7
    c1 = m._objective_constant
    false_dim = m._lit_to_dimacs(m._get_bool_constant_literal(False))
    w1 = sum(w for w, c in m._soft if w > 0 and len(c) == 1 and c[0] == false_dim)
    m.obj = a + 2
    c2 = m._objective_constant
    w2 = sum(w for w, c in m._soft if w > 0 and len(c) == 1 and c[0] == false_dim)
    assert c1 == c2 == 0
    assert w1 != w2
    assert w2 == 2


def test_objective_precision_stays_locked_after_zeroing_a_term():
    model = Model()
    term = model.obj.add(model.bool(), weight=3)
    model.obj.update(term, weight=0)

    with pytest.raises(ValueError, match="precision"):
        model.set_objective_precision(decimals=2)

    model.obj.clear()
    model.set_objective_precision(decimals=2)

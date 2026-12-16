from __future__ import annotations

from typing import List, Optional

import pytest

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus
from hermax.model import Model, SoftRef


class FakeIPSoft(IPAMIRSolver):
    """Minimal IPAMIR fake focused on soft-term behavior."""

    def __init__(self, formula=None):
        super().__init__()
        self.clauses: list[list[int]] = []
        self.soft_updates: list[tuple[int, int]] = []
        self.soft_map: dict[int, int] = {}
        self.soft_relaxed: list[tuple[list[int], int, int]] = []
        self._status = SolveStatus.UNKNOWN
        self._nv = int(getattr(formula, "nv", 0) if formula is not None else 0)

    def add_clause(self, clause: list[int]) -> None:
        self.clauses.append(list(clause))
        for l in clause:
            self._nv = max(self._nv, abs(int(l)))

    def set_soft(self, lit: int, weight: int) -> None:
        # IPAMIR-style semantics: set/replace by literal (not accumulation).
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
        return "fake-soft"

    def close(self) -> None:
        return None

    def new_var(self) -> int:
        self._nv += 1
        return self._nv


def test_add_soft_returns_softref_single_clause():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 3)
    assert isinstance(ref, SoftRef)
    assert len(ref.soft_ids) == 1


def test_soft_integer_predicate_returns_one_updateable_preference():
    m = Model()
    x = m.int("x", 0, 5)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft((x >= 1) & (x >= 2), 2)
    assert len(ref.soft_ids) == 1
    # grouped handle should be usable as one update target
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    before = len(s.soft_updates)
    m.obj.update(ref, weight=9)
    assert len(s.soft_updates) >= before + len(ref.soft_ids)


def test_numeric_obj_iadd_creates_soft_costs():
    m = Model()
    a = m.bool("a")
    m.obj += 4 * a
    r = m.solve()
    assert r.status in {"optimum", "interrupted_sat"}


def test_numeric_obj_repeated_iadd_is_additive_at_model_level():
    m = Model()
    a = m.bool("a")
    m.obj += 2 * a
    m.obj += 2 * a
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    assert sum(weight for _, weight in s.soft_updates) == 4
    m.close_incremental()
    m &= a
    assert m.solve().cost == 4


def test_targeted_relaxation_for_multiclause_group_uses_single_soft_penalty():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    grp = (a | b).implies(~a | ~b)  # multi-clause group
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(grp, 7)
    assert len(ref.soft_ids) == 1
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    # one penalty registration for the logical group
    assert len(s.soft_updates) == 1
    # and gated network appears as hard clauses in replay
    assert len(s.clauses) > 0


def test_targeted_relaxation_for_pbconstraint_uses_single_soft_penalty():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a + b <= 1, 5)
    assert len(ref.soft_ids) == 1


def test_update_soft_weight_by_softref_updates_all_group_members():
    m = Model()
    x = m.int("x", 0, 5)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(x >= 3, 3)
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 9)
    # group update touches every lowered soft
    assert sum(1 for _lit, w in s.soft_updates if w == 9) >= len(ref.soft_ids)


def test_update_soft_weight_softref_reaches_every_lowered_member():
    m = Model()
    x = m.int("x", 0, 5)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft((x >= 2) & (x <= 4), 3)
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    before = len(s.soft_updates)
    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 8)
    assert len(s.soft_updates) >= before + len(ref.soft_ids)
    assert all(m._soft[m._soft_id_to_index[sid]][0] == 8 for sid in ref.soft_ids)


def test_update_soft_weight_rejects_non_softref_targets():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 2)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(99999, 5)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(object(), 4)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref.soft_ids[0], 4)
    with pytest.raises(TypeError, match="SoftRef"):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft([ref.soft_ids[0]], 4)


def test_update_soft_weight_rejects_nonpositive():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 2)
    with pytest.raises(ValueError):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref, 0)
    with pytest.raises(ValueError):
        with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
            m.obj.update_soft(ref, -1)


def test_incremental_update_uses_set_semantics_not_accumulate_for_same_lit():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(~a, 5)
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    lit = s.soft_updates[-1][0]
    m.obj.update(ref, weight=9)
    m.obj.update(ref, weight=11)
    assert s.soft_map[lit] == 11
    # two updates recorded; same key overwritten in map
    assert s.soft_updates[-1] == (lit, 11)


def test_incremental_add_soft_after_bind_routes_new_soft_immediately():
    m = Model()
    a = m.bool("a")
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    before = len(s.soft_updates)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(a, 4)
    assert len(s.soft_updates) == before + 1
    assert s.soft_updates[-1][1] == 4


def test_incremental_multiclause_soft_uses_relaxation_literal_mapping():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a | b, 3)  # single clause OR => unit soft over clause, still one id
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    assert len(ref.soft_ids) == 1
    # Clause with 2 lits should route via relaxed form in incremental adapter.
    assert len(s.soft_relaxed) == 1


def test_prebind_weight_update_persists_and_is_used_when_binding_solver():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(~a, 2)
    m.obj.update(ref, weight=7)  # before any backend bind
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    lit = s.soft_updates[-1][0]
    assert s.soft_map[lit] == 7


def test_sat_bound_model_rejects_soft_weight_updates():
    m = Model()
    a = m.bool("a")
    m.solve(backend="sat")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 1)
    with pytest.raises(ValueError):
        m.obj.update(ref, weight=2)


def test_add_soft_group_keeps_group_mapping_integrity():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        r1 = m.obj.add_soft(a, 1)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        r2 = m.obj.add_soft(b, 2)
    assert r1.group_id != r2.group_id
    assert len(r1.soft_ids) == 1
    assert len(r2.soft_ids) == 1


def test_integer_cost_weight_replacement_is_sound():
    m = Model()
    x = m.int("x", 5, 10)
    m.obj.set(x, weight=2)
    res1 = m.solve()
    assert res1.ok
    assert res1[x] == 5
    assert res1.cost == 10

    m.obj.set(x, weight=3)
    res2 = m.solve()
    assert res2.ok
    assert res2[x] == 5
    assert res2.cost == 15


def test_numeric_addition_preserves_term_coefficients_alongside_preferences():
    m = Model()
    x1 = m.bool("x1")
    x2 = m.bool("x2")

    # Force selecting at least one variable.
    m &= x1 | x2

    # Add the numeric cost 2*x1 + 5*x2 with base weight 1.
    # Relative cost ratio is 2:5 (x2 is 2.5x more expensive than x1).
    m.obj.add(2 * x1 + 5 * x2, weight=1)

    # Competing soft objective favoring x2=True (incurs penalty of 15 if x2 is False).
    m.obj.add(~x2, weight=15)

    # Add nine more copies of the numeric cost, retaining the preference.
    # The updated objective must represent 10 * (2*x1 + 5*x2) = 20*x1 + 50*x2.
    # - If x1=True, x2=False: obj1 penalty is 20, obj2 penalty is 15 -> total cost = 35.
    # - If x1=False, x2=True: obj1 penalty is 50, obj2 penalty is 0  -> total cost = 50.
    # Soundness requires the solver to choose x1=True, x2=False with optimal cost 35.
    m.obj.add(2 * x1 + 5 * x2, weight=9)

    res = m.solve()
    assert res.ok
    assert res[x1] is True
    assert res[x2] is False
    assert res.cost == 35

"""The preprocessing switch changes optimization, never compilation semantics."""

import itertools

import pytest
from hermax.model import Model, sum_expr
from hermax.model.compilation.presolve.planner import Facts


@pytest.mark.parametrize("eager", [False, True])
@pytest.mark.parametrize("threshold", [None, 2])
def test_disabled_preprocessing_skips_planning_and_preserves_solutions(
    monkeypatch, eager, threshold
):
    m = Model()
    m.set_preprocessing(False)
    m.set_eager_compilation(eager)
    m.set_integer_binary_threshold(threshold)

    def forbidden(*args, **kwargs):
        raise AssertionError("semantic preprocessing ran while disabled")

    monkeypatch.setattr(Facts, "plan", forbidden)
    x, y = m.int("x", 0, 9), m.int("y", 0, 9)
    g = m.bool("g")
    m &= x + y == 9
    m &= (x >= 4).iff(g)
    m &= m.gcc([x, y], [4, 5], [1, 1], closed=True).only_if(g)
    if not eager:
        assert x._encoding_pending and y._encoding_pending
    m.prepare()
    assert (x._physical_integer().lb, x._physical_integer().ub) == (0, 9)
    try:
        for a, b in itertools.product(range(10), repeat=2):
            for on in (False, True):
                expected = a + b == 9 and on == (a >= 4) and (not on or {a, b} == {4, 5})
                r = m.solve(assumptions=[x == a, y == b, g if on else ~g])
                assert r.ok == expected
        m &= x >= 4
        assert m.solve().ok
        assert not m.solve(assumptions=[x == 3]).ok
        assert m._semantic.last["preprocessing_disabled"] == 1
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_switch_with_pending_rows_and_live_objective(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 20)
    y = m.int("y", 0, 20)
    z = m.int("z", 0, 20)
    m &= x >= 8
    m &= x + y == 20
    m.set_preprocessing(False)  # Pending rows captured with preprocessing on.
    m &= x <= 12
    h = m.obj.add(5 + x - y + z, weight=2)
    try:
        r = m.solve()
        assert r.ok and r.cost == 2 and r[x] == 8 and r[y] == 12
        assert x._physical_integer().lb == 0
        m.set_preprocessing(True)
        m &= z == x - 6
        m.obj.update(h, weight=3)
        r = m.solve()
        assert r.ok and r.cost == 9 and r[x] == 8 and r[z] == 2
        assert not m.solve(assumptions=[x == 7]).ok
        m.set_preprocessing(False)
        m &= x >= 10
        m.obj.update(h, weight=1)
        r = m.solve()
        assert r.ok and r.cost == 9 and r[x] == 10
        m.set_preprocessing(True)
        assert not m.solve(assumptions=[x == 9]).ok
        assert m.solve(assumptions=[x == 11]).cost == 12
    finally:
        m.close_incremental()


def test_reenable_preprocessing_uses_new_facts():
    m = Model()
    m.set_preprocessing(False)
    x = m.int("x", 0, 20)
    m &= x == 3
    m.compile()
    m.set_preprocessing(True)
    y = m.int("y", 0, 20)
    m &= y == 8
    m.compile()
    assert x._physical_integer().lb == 0 and y._physical_integer().lb == 8
    r = m.solve()
    assert r.ok and r[x] == 3 and r[y] == 8
    m.close_incremental()

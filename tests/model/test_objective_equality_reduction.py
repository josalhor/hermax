"""Preserve original objective values under exact-demand preprocessing."""

import itertools
import pytest
from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("tiered", [False, True])
def test_exact_demand_shift_and_reweight(threshold, tiered):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z = [m.int(k, 0, 4) for k in "xyz"]
    b = m.bool("b")
    m &= x + y + z == 4
    cost = 7 * x + 11 * y + 9 * z + 3 * b
    obj = m.tier_obj if tiered else m.obj
    term = obj.add(cost)
    assert all(v._encoding_pending for v in (x, y, z))
    m.compile()
    assert m._semantic.coverage["objective_equality_shifts"] == 1
    try:
        optimum = m.solve()
        assert optimum.ok and optimum.cost == 28 and optimum[x] == 4
        for weight in (1, 3):
            obj.update(term, weight=weight)
            for a, c, d in itertools.product(range(5), repeat=3):
                if a + c + d != 4:
                    continue
                for flag in (False, True):
                    result = m.solve(assumptions=[x == a, y == c, z == d, b if flag else ~b])
                    assert result.ok
                    assert result.cost == weight * (7 * a + 11 * c + 9 * d + 3 * flag)
                    assert result[cost] == 7 * a + 11 * c + 9 * d + 3 * flag
    finally:
        m.close_incremental()


def test_guarded_demand_is_not_an_unconditional_cost_shift():
    m = Model()
    x, y = m.int("x", 0, 4), m.int("y", 0, 4)
    g = m.bool("g")
    m &= (x + y == 4).only_if(g)
    m.obj += 7 * x + 9 * y
    try:
        assert m.solve(assumptions=[~g]).cost == 0
        assert m.solve(assumptions=[g]).cost == 28
        assert not m._semantic.coverage["objective_equality_shifts"]
    finally:
        m.close_incremental()


def test_shift_after_incremental_compile_preserves_cost():
    m = Model()
    x, y = m.int("x", 0, 6), m.int("y", 0, 6)
    m &= x + y == 6
    m.compile()
    m.obj += 8 * x + 10 * y
    try:
        assert m.solve().cost == 48
        assert m.solve(assumptions=[y == 4]).cost == 56
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("tiered", [False, True])
def test_fixed_predicate_cost_shift_and_incremental_reweight(threshold, tiered):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 20)
    g = m.bool("g")
    m &= x >= 8
    m &= x <= 12
    m &= (x >= 10).only_if(g)
    probes = [x >= i for i in range(1, 21)]
    cost = 100 + sum((2 * i - 21) * p for i, p in enumerate(probes, 1))
    # Positive original objective throughout the declared interval.
    cost = cost + 10
    obj = m.tier_obj if tiered else m.obj
    handle = obj.add(cost)
    m.compile()
    assert m._semantic.coverage["objective_fixed_predicates"] >= 16
    try:
        for weight in (1, 3):
            obj.update(handle, weight=weight)
            for v, on in itertools.product(range(8, 13), (False, True)):
                r = m.solve(assumptions=[x == v, g if on else ~g])
                assert r.ok == (not on or v >= 10)
                if r.ok:
                    expected = 110 + sum(2 * i - 21 for i in range(1, v + 1))
                    assert r.cost == weight * expected
                    assert r[cost] == expected
        assert m.solve(assumptions=[~g, x == 8]).ok
    finally:
        m.close_incremental()

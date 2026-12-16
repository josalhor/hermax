"""Exactly-one cost shifts preserve numeric and incremental objective contracts."""
from itertools import product

import pytest

from hermax.model import Model


@pytest.mark.parametrize("tiered", [False, True])
@pytest.mark.parametrize("compile_first", [False, True])
def test_onehot_cost_preserves_signed_literal_costs(tiered, compile_first):
    m = Model()
    a, b, c = [m.bool(k) for k in "abc"]
    m &= a + ~b + c == 1
    if compile_first:
        m.compile()
    obj = m.tier_obj if tiered else m.obj
    cost = 7*a + 8*~b + 10*c
    ref = obj.add(cost)
    m.compile()
    assert m._semantic.coverage["objective_onehot_shifts"] >= 1
    try:
        for weight in (1, 3):
            obj.update(ref, weight=weight)
            for av, bv, cv in product((False, True), repeat=3):
                result = m.solve(assumptions=[a if av else ~a, b if bv else ~b,
                                             c if cv else ~c])
                expected = av + (not bv) + cv == 1
                assert result.ok == expected
                if expected:
                    assert result.cost == weight * (7*av + 8*(not bv) + 10*cv)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("kind", ["guarded", "amo", "partial", "fractional"])
def test_onehot_cost_does_not_use_incomplete_or_scoped_witnesses(kind):
    m = Model()
    a, b, c, g = [m.bool(k) for k in "abcg"]
    if kind == "guarded":
        m &= (a+b+c == 1).only_if(g)
    elif kind == "amo":
        m &= a+b+c <= 1
    else:
        m &= a+b+c == 1
    if kind == "fractional":
        m.set_objective_precision(decimals=2)
    m.obj += 7*a + 8*b + (0 if kind == "partial" else 10)*c
    try:
        result = m.solve(assumptions=[~g])
        assert result.ok
        assert result.cost == (7 if kind == "fractional" else 0)
        assert not m._semantic.coverage["objective_onehot_shifts"]
    finally:
        m.close_incremental()


def test_constant_onehot_cost_is_still_numeric():
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= a + b == 1
    m.obj += 7*a + 7*b
    try:
        result = m.solve()
        assert result.ok and result.cost == 7
    finally:
        m.close_incremental()

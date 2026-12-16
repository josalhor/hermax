"""Native demand projection and exact objective shift regressions."""
from itertools import product

import pytest

from hermax.model import Model, sum_expr


@pytest.mark.parametrize("threshold", [None, 2])
def test_capacity_projection_and_objective_cost(threshold):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    flags = list(m.bool_vector("open", 3))
    xs = [[m.int(f"x_{i}_{j}", 0, 2) for j in range(2)] for i in range(3)]
    for j in range(2):
        m &= sum_expr(x[j] for x in xs) == 2
    for g, x in zip(flags, xs):
        m &= sum_expr(x) <= 3*g
    m &= sum_expr(flags) <= 2
    cost = sum_expr((7+i)*g for i, g in enumerate(flags)) + sum_expr(
        (1+i+j)*x for i, line in enumerate(xs) for j, x in enumerate(line))
    ref = m.obj.add(cost)
    m.compile()
    assert m._semantic.coverage["capacity_demand"] == 1
    assert m._semantic.coverage["capacity_minimum_load"] == 3
    assert m._semantic.coverage["objective_boolean_equality_shifts"] >= 1
    try:
        # Every activation pattern is tested, including the forbidden counts.
        for active in product((False, True), repeat=3):
            result = m.solve(assumptions=[g if a else ~g for g, a in zip(flags, active)])
            assert result.ok == (sum(active) == 2)
            if result.ok:
                assert result.cost == result[cost]
        m.obj.update(ref, weight=3)
        result = m.solve()
        assert result.ok and result.cost == 3*result[cost]
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_gated_copy_demand_projects_to_source_slots(threshold):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    sources = [m.int(f"s{i}", 0, 2) for i in range(2)]
    flags = list(m.bool_vector("b", 2))
    copies = [[m.int(f"p{i}_{j}", 0, 2) for j in range(2)] for i in range(2)]
    for x, row in zip(sources, copies):
        for g, y in zip(flags, row):
            m &= (y == x).only_if(g)
            m &= (y == 0).only_if(~g)
    m &= sum_expr((1 << j)*y for row in copies for j, y in enumerate(row)) >= 3
    m.compile()
    assert m._semantic.coverage["gated_copy_demand"] == 1
    try:
        for a, b, p, q in product(range(3), range(3), (False, True), (False, True)):
            result = m.solve(assumptions=[sources[0] == a, sources[1] == b,
                                         flags[0] if p else ~flags[0],
                                         flags[1] if q else ~flags[1]])
            assert result.ok == ((a+b)*(p+2*q) >= 3)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("hard_budget", [True, False])
def test_inverse_product_with_hard_budget(threshold, hard_budget):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    layout = list(m.int_vector("layout", 2, 0, 3))
    bits = list(m.bool_vector("bits", 2))
    extra = m.bool("extra")
    production = bits[0] + 2*bits[1]
    total = production + extra
    m &= sum_expr(layout) == 3
    for i, other in enumerate((4, 3)):
        parts = list(m.int_vector(f"parts{i}", 2, 0, 3))
        for bit, part in zip(bits, parts):
            m &= (part == layout[i]).only_if(bit)
            m &= (part == 0).only_if(~bit)
        m &= parts[0] + 2*parts[1] + other <= 3*total
    m &= (total <= 2) if hard_budget else (total >= 2)
    m.obj += total
    m.compile()
    key = "gated_product_upper" if hard_budget else "conditional_product_cuts"
    assert m._semantic.coverage[key] == 1
    try:
        for p, q, e in product((False, True), repeat=3):
            result = m.solve(assumptions=[bits[0] if p else ~bits[0],
                                         bits[1] if q else ~bits[1],
                                         extra if e else ~extra])
            n = int(p) + 2*int(q)
            t = n + int(e)
            expected = (t <= 2 if hard_budget else t >= 2) and any(
                n*a + 4 <= 3*t and n*(3-a) + 3 <= 3*t
                for a in range(4))
            assert result.ok == expected
            if result.ok:
                assert result.cost == t
    finally:
        m.close_incremental()

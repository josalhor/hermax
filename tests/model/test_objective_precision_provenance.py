"""Arithmetic expressions should not change when precision is configured."""

import pytest
from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("before", [False, True])
def test_weighted_integer_cost_does_not_depend_on_expression_timing(threshold, before):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 7)
    alternative = m.bool("alternative")
    m &= (x == 0).only_if(alternative)
    m &= (x == 6).only_if(~alternative)
    if before:
        expression = 2 * x
    m.set_objective_precision(decimals=2)
    if not before:
        expression = 2 * x
    m.obj.add(expression, weight=0.007)
    m.obj += 0.07 * alternative
    r = m.solve()
    assert r.status == "optimum"
    assert r[x] == 6 and not r[alternative]
    assert r.cost == 0.06


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("before", [False, True])
def test_weighted_shifted_integer_cost_does_not_depend_on_expression_timing(threshold, before):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 3, 5)
    m &= x == 3
    if before:
        expression = x + 1
    m.set_objective_precision(decimals=2)
    if not before:
        expression = x + 1
    m.obj.add(expression, weight=0.125)
    assert m.solve().cost == 0.48


@pytest.mark.parametrize("threshold", [None, 2, 8])
@pytest.mark.parametrize("tiered", [False, True])
def test_rounding_preserves_original_integer_coefficients_through_composition(threshold, tiered):
    from hermax.model import sum_expr

    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", -2, 5)
    y = m.int("y", 3, 8)
    a = m.bool("a")
    # Build and mutate before setting precision. x has total coefficient 3.
    expr = sum_expr([x, y, x, 3 * a, 1])
    expr.add(x, inplace=True)
    expr.sub(2 * y, inplace=True)
    m.set_objective_precision(decimals=2)
    objective = m.tier_obj if tiered else m.obj
    handle = objective.add(expr, weight=0.007)
    for weight in (0.007, 0.016, 0.007):
        objective.update(handle, weight=weight)
        for xv, yv, av in [(-2, 3, False), (0, 5, True), (5, 8, False), (2, 7, True)]:
            # Quantize each original coefficient, including the offset.
            expected = (
                sum(
                    round(weight * coefficient * 100) * value
                    for coefficient, value in [(3, xv), (-1, yv), (3, int(av)), (1, 1)]
                )
                / 100
            )
            result = m.solve(assumptions=[x == xv, y == yv, a if av else ~a])
            assert result.ok and result.cost == pytest.approx(expected)
    m.close_incremental()

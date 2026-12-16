from itertools import product
from operator import eq, ge, gt, le, lt, ne

import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("bounds", [(-9, 9), (-9, -1), (-9, 0), (0, 9), (-2, -2)])
@pytest.mark.parametrize("divisor", [-12, -3, -1, 1, 3, 12])
def test_truncated_division_has_exact_projection(operation, threshold, bounds, divisor):
    model = Model()
    model.set_integer_binary_threshold(threshold)
    x = model.int("x", *bounds)
    out = getattr(model, operation)(x, divisor, name="result")
    assert out.name == "result"
    for value in range(x.lb, x.ub + 1):
        magnitude, remainder = divmod(abs(value), abs(divisor))
        quotient = -magnitude if (value < 0) != (divisor < 0) else magnitude
        remainder = -remainder if value < 0 else remainder
        expected = quotient if operation == "trunc_div" else remainder

        assumptions = list(x._exact_value_atoms(value))
        result = model.solve(assumptions=assumptions)
        assert result.ok and result[out] == expected

        if expected > out.lb:
            assert model.solve(assumptions=[*assumptions, out < expected]).status == "unsat"
        if expected < out.ub:
            assert model.solve(assumptions=[*assumptions, out > expected]).status == "unsat"


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
@pytest.mark.parametrize("bad, error", [(0, ValueError), (True, ValueError), (3.0, TypeError)])
def test_truncated_division_rejects_invalid_divisor_without_realizing_operand(
    operation, bad, error
):
    model = Model()
    x = model.int("x", -9, 9) // 2
    with pytest.raises(error):
        getattr(model, operation)(x, bad)
    assert x._realized is None


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
def test_truncated_division_composes_with_lazy_operand_and_objective(operation):
    model = Model()
    y = model.int("y", -9, 9)
    x = abs(y) // 2
    build = getattr(model, operation)
    out = build(x, -3)
    assert build(x, -3) is out
    model &= y <= -7
    model &= out <= 1
    model.obj.set(out)
    result = model.solve()
    assert result.status == "optimum"
    assert result.cost == result[out] == (-1 if operation == "trunc_div" else 0)


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
def test_truncated_division_rejects_an_operand_owned_by_another_model(operation):
    model = Model()
    x = Model().int("x", -9, 9) // 2
    with pytest.raises(ValueError, match="different models"):
        getattr(model, operation)(x, 3)
    assert x._realized is None


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
def test_truncated_division_accepts_a_name_matching_anonymous_allocation(operation):
    model = Model()
    x = abs(model.int("x", -9, 9))
    out = getattr(model, operation)(x, -3, name="_v1")
    assert out.name == "_v1"


def test_wide_division_materialization_limit():
    model = Model()
    x = model.int("x", -20, 20)
    divisor = model.int("d", 0, 17)
    with pytest.raises(NotImplementedError, match="16 nonzero"):
        model.trunc_div(x, divisor).value
    with pytest.raises(NotImplementedError, match="16 nonzero"):
        model.trunc_mod(x, divisor)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("bounds", [(-9, 9), (1, 17), (-17, -1)])
def test_wide_quotient_comparisons(threshold, bounds):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", -11, 11), m.int("y", *bounds)
    q = m.trunc_div(x, y)
    checks = []
    for op, cut in product((eq, ne, lt, le, gt, ge), (-2, -1, 0, 1, 2)):
        flag = m.bool()
        m &= op(q, cut).iff(flag)
        checks.append((op, cut, flag.id))
    assert q._value is None
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for a, b in product(range(-11, 12), range(y.lb, y.ub + 1)):
            fixed = [
                m._lit_to_dimacs(lit)
                for v, n in [(x, a), (y, b)]
                for lit in v._exact_value_atoms(n)
            ]
            expected = [flag if b and op(int(a / b), cut) else -flag for op, cut, flag in checks]
            assert solver.solve(assumptions=fixed + expected), (a, b)
            for lit in expected:
                assert not solver.solve(assumptions=fixed + [-lit]), (a, b, lit)


@pytest.mark.parametrize("threshold", [None, 2])
def test_divisor_tails_and_undefined_defaults(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", -3, 3), m.int("y", -25, 25)
    q, r = m.trunc_div(x, y), m.trunc_mod(x, y)
    value = q.value_or(-5)
    assert r.value_or(0) is r.value
    equal, different = m.bool(), m.bool()
    m &= (~(q == 1)).iff(equal)
    m &= (q != 1).iff(different)
    for a, b in product(range(-3, 4), (-25, -4, -3, -1, 0, 1, 3, 4, 25)):
        result = m.solve(assumptions=[x == a, y == b])
        quotient = int(a / b) if b else 0
        assert result.ok
        assert result[value] == (quotient if b else -5)
        assert result[r.value] == (a - b * quotient if b else 0)
        assert result[equal] == (quotient != 1)
        assert result[different] == (b != 0 and quotient != 1)


def test_wide_division_guard_does_not_require_a_nonzero_divisor():
    m = Model()
    m.set_integer_binary_threshold(2)
    x = m.int("x", -5, 5)
    y = m.int("y", -1_000_000, 1_000_000)
    guard = m.bool()
    q = m.trunc_div(x, y)
    condition = q == 2
    assert m.solve(assumptions=[y == 0]).ok
    m &= condition.only_if(guard)
    assert m.solve(assumptions=[~guard, y == 0]).ok
    assert not m.solve(assumptions=[guard, y == 0]).ok
    assert m.solve(assumptions=[guard, x == -5, y == -2]).ok
    assert not m.solve(assumptions=[guard, x == -5, y == 2]).ok
    assert q._value is None

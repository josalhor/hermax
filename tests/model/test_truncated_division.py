import pytest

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
def test_truncated_division_rejects_invalid_divisor_without_realizing_operand(operation, bad, error):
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


@pytest.mark.parametrize("operation", ["trunc_div", "trunc_mod"])
def test_truncated_division_rejects_a_wide_variable_divisor(operation):
    model = Model()
    x = model.int("x", -9, 9)
    divisor = model.int("d", 0, 17)
    with pytest.raises(NotImplementedError, match="16 nonzero"):
        getattr(model, operation)(x, divisor)

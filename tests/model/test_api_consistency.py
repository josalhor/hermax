"""Conservative symmetry extensions: no new implicit expression conversions."""

import itertools
import operator

import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("kind", ["vector", "constants"])
@pytest.mark.parametrize(
    "op,reverse_op",
    [
        (operator.eq, operator.eq),
        (operator.ne, operator.ne),
        (operator.lt, operator.gt),
        (operator.le, operator.ge),
        (operator.gt, operator.lt),
        (operator.ge, operator.le),
    ],
)
def test_element_comparison_operand_order_preserves_encoding(threshold, kind, op, reverse_op):
    def build(reverse):
        m = Model()
        m.set_integer_binary_threshold(threshold)
        i = m.int("i", 1, 2)
        x = m.int("x", -2, 2)
        if kind == "vector":
            values = m.int_vector("v", 3, -1, 2)
            element = values[i]
            variables = [i, x, values[1], values[2]]
        else:
            element = [-1, 2] @ i
            variables = [i, x]
        flag = m.bool("flag")
        before = m._next_id, len(m._hard), len(m._pending_literal_defs)
        constraint = op(x, element) if reverse else reverse_op(element, x)
        assert before == (m._next_id, len(m._hard), len(m._pending_literal_defs))
        m &= constraint.iff(flag)
        return m, variables, flag, m.to_cnf()

    m, variables, flag, cnf = build(True)
    _, _, _, forward_cnf = build(False)
    assert cnf.nv == forward_cnf.nv and cnf.clauses == forward_cnf.clauses
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product(*(range(v.lb, v.ub + 1) for v in variables)):
            index, xval, *entries = values
            selected = (entries if kind == "vector" else [-1, 2])[index - 1]
            fixed = [
                m._lit_to_dimacs(lit)
                for var, value in zip(variables, values)
                for lit in var._exact_value_atoms(value)
            ]
            expected = op(xval, selected)
            assert solver.solve(assumptions=[*fixed, m._lit_to_dimacs(flag if expected else ~flag)])
            assert not solver.solve(
                assumptions=[*fixed, m._lit_to_dimacs(~flag if expected else flag)]
            )


@pytest.mark.parametrize("threshold", [None, 2])
def test_minimum_literals_constants_and_lazy_integer_operations(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", -3, 3)
    y = m.int("y", 0, 6)
    b = m.bool("b")
    quotient = y // 2
    items = [x, ~b, 1, True, quotient]
    minimum = m.min(items)
    assert m.min(reversed(items)) is minimum
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        for xv, yv, bv, mv in itertools.product(
            range(x.lb, x.ub + 1),
            range(y.lb, y.ub + 1),
            (False, True),
            range(minimum.lb, minimum.ub + 1),
        ):
            fixed = [
                m._lit_to_dimacs(lit)
                for var, value in [(x, xv), (y, yv), (minimum, mv)]
                for lit in var._exact_value_atoms(value)
            ]
            fixed.append(m._lit_to_dimacs(b if bv else ~b))
            assert solver.solve(assumptions=fixed) is (mv == min(xv, not bv, 1, yv // 2))


@pytest.mark.parametrize("kind", ["literal", "constant", "bool"])
def test_minimum_singleton_conversion_adds_no_sat_variables(kind):
    m = Model()
    b = m.bool("b")
    value = {"literal": ~b, "constant": -3, "bool": True}[kind]
    before = m._next_id, len(m._hard), len(m._pending_literal_defs)
    assert m.min([value]) is m.as_int(value)
    assert before == (m._next_id, len(m._hard), len(m._pending_literal_defs))


def test_minimum_normalization_matches_explicit_views():
    results = []
    for explicit in (False, True):
        m = Model()
        x = m.int("x", -2, 3)
        b = m.bool("b")
        items = [x, ~b, 1]
        m.min([m.as_int(v) for v in items] if explicit else items)
        cnf = m.to_cnf()
        results.append((cnf.nv, cnf.clauses))
    assert results[0] == results[1]


def test_minimum_validates_all_inputs_before_realizing_lazy_operations():
    m = Model()
    x = m.int("x", 0, 6)
    lazy = x // 2
    m.bool("taken")
    before = m._next_id, len(m._hard), len(m._pending_literal_defs)
    with pytest.raises(TypeError):
        m.min([lazy, x + 1])
    with pytest.raises(TypeError):
        m.min([lazy, 1.5])
    with pytest.raises(ValueError, match="different models|belong"):
        m.min([lazy, Model().int("foreign", 0, 2)])
    with pytest.raises(ValueError, match="already registered"):
        m.min([lazy, x], name="taken")
    assert lazy._realized is None
    assert before == (m._next_id, len(m._hard), len(m._pending_literal_defs))


def test_unapproved_implicit_conversions_remain_unsupported():
    m = Model()
    x = m.int("x", 0, 3)
    y = m.int("y", 0, 3)
    values = m.int_vector("values", 4, 0, 3)
    before = m._next_id, len(m._hard), len(m._pending_literal_defs)
    for operation in (
        lambda: x * y,
        lambda: values[x] + y,
        lambda: m.as_int(x + y),
        lambda: m.max([x + y]),
        lambda: m.min([x + y]),
    ):
        with pytest.raises(TypeError):
            operation()
    assert before == (m._next_id, len(m._hard), len(m._pending_literal_defs))

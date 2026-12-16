from itertools import product
from operator import eq, ge, gt, le, lt, ne

import pytest
from pysat.solvers import Solver

from hermax.model import Model
from hermax.model.compilation.circuit import ExactCircuit


@pytest.mark.parametrize("shared,negative_first", product([False, True], repeat=2))
def test_exact_xor_polarities(shared, negative_first):
    model = Model()
    x, y = model.bool(), model.bool()
    with ExactCircuit(model, shared=shared) as gates:
        first = gates.xor2(~x if negative_first else x, y)
        signals = [gates.xor2(a, b) for a in (x, ~x) for b in (y, ~y)]
        mux = gates.ite(x, y, ~y)
    if not shared:
        for clause in gates.clauses:
            model &= clause
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        for a, b in product([False, True], repeat=2):
            inputs = [x.id if a else -x.id, y.id if b else -y.id]
            parity = a ^ b
            expected = [parity ^ negative_first, parity, not parity, not parity, parity, not parity]
            assert solver.solve(assumptions=inputs)
            for out, value in zip([first, *signals, mux], expected):
                wrong = model._lit_to_dimacs(~out if value else out)
                assert not solver.solve(assumptions=[*inputs, wrong])


def test_partial_reflected_comparisons():
    m = Model()
    x, i = m.int("x", 0, 2), m.int("i", -1, 1)
    item = m.element([2, 0], i)
    flags = []
    for op in (eq, ne, lt, le, gt, ge):
        for lhs in (x, x + 1):
            flag = m.bool()
            m &= op(lhs, item).iff(flag)
            flags.append((flag, op, int(lhs is not x)))
    for a, j in product(range(3), range(-1, 2)):
        result = m.solve(assumptions=[x == a, i == j])
        assert result.ok
        for flag, op, delta in flags:
            assert result[flag] == (j >= 0 and op(a + delta, [2, 0][j]))
    with pytest.raises(TypeError):
        bool(item)


def test_gcc_repeated_columns():
    m = Model()
    x, n = m.int("x", 0, 2), m.int("n", 0, 2)
    flag = m.bool()
    m &= m.gcc([x, 1], [1, 1], [2, n], closed=True).iff(flag)
    for a, count, bit in product(range(3), range(3), (False, True)):
        result = m.solve(assumptions=[x == a, n == count, flag if bit else ~flag])
        assert result.ok == (bit == (a == 1 and count == 2))


@pytest.mark.parametrize("kind", ["duration", "demand"])
def test_optional_fixed_invalid_task(kind):
    m = Model()
    x, flag = m.int("x", 0, 1), m.bool()
    if kind == "duration":
        constraint = m.no_overlap([x], [-1], presence=[True])
    else:
        constraint = m.cumulative([x], [1], [-1], 1, presence=[True])
    m &= constraint.iff(flag)
    assert m.solve(assumptions=[~flag]).ok
    assert not m.solve(assumptions=[flag]).ok


@pytest.mark.parametrize("binary", [False, True])
def test_constant_target_signed_partial_functions(binary):
    m = Model()
    m.set_integer_binary_threshold(2 if binary else None)
    x, y = m.int("x", -5, 5), m.int("y", -3, 3)
    flags = []
    for operation in (m.trunc_div, m.trunc_mod):
        expression = operation(x, y)
        for k in range(-6, 7):
            flag = m.bool()
            m &= (expression == k).iff(flag)
            flags.append((flag, operation, k))
    for a, b in product(range(-5, 6), range(-3, 4)):
        assumed = [x == a, y == b]
        answer = m.solve(assumptions=assumed)
        assert answer.ok
        q = int(a / b) if b else 0
        for flag, operation, k in flags:
            value = q if operation == m.trunc_div else a - b * q
            expected = bool(b) and value == k
            assert answer[flag] == expected
            assert not m.solve(assumptions=[*assumed, ~flag if expected else flag]).ok


@pytest.mark.parametrize("binary", [False, True])
def test_constant_lookup_repeated_indices_and_nested_equivalence(binary):
    m = Model()
    m.set_integer_binary_threshold(2 if binary else None)
    x, y = m.int("x", -1, 2), m.int("y", 0, 3)
    a, b = m.bool(), m.bool()
    lookup = m.nd_element([[1, 2], [3, 1]], [x, x])
    c = (lookup == y).iff(a).iff(b)
    assert m.solve(assumptions=[x == -1, y == 2, a, b]).ok
    m &= c
    m &= c
    for i, j, p, q in product(range(-1, 3), range(4), (False, True), (False, True)):
        expected = (i in (0, 1) and j == 1) == p
        assumptions = [x == i, y == j, a if p else ~a, b if q else ~b]
        assert m.solve(assumptions=assumptions).ok == (expected == q)


@pytest.mark.parametrize("endpoint", [0, 3])
def test_all_equal_except_endpoint_with_repeated_inputs(endpoint):
    m = Model()
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    guard, flag = m.bool(), m.bool()
    relation = m.all_equal_except([x, y, x, endpoint], [endpoint])
    m &= relation.only_if(guard)
    m &= relation.iff(flag)
    for i, j, enabled in product(range(4), range(4), (False, True)):
        expected = i == j or endpoint in (i, j)
        assumed = [x == i, y == j, guard if enabled else ~guard]
        answer = m.solve(assumptions=assumed)
        assert answer.ok == (expected or not enabled)
        if answer.ok:
            assert answer[flag] == expected
            assert not m.solve(assumptions=[*assumed, ~flag if expected else flag]).ok


@pytest.mark.parametrize("binary", [False, True])
def test_maximum_nvalue_permutation_with_offsets_and_constants(binary):
    m = Model()
    m.set_integer_binary_threshold(2 if binary else None)
    x, y = m.int("x", -2, 1), m.int("y", -1, 1)
    flag = m.bool()
    m &= (m.nvalue([-2, x, 0, y]) == 4).iff(flag)
    for a, b, bit in product(range(-2, 2), range(-1, 2), [False, True]):
        assumptions = [x == a, y == b, flag if bit else ~flag]
        assert m.solve(assumptions=assumptions).ok == (bit == (len({-2, a, 0, b}) == 4))


def test_nvalue_tight_maximum_allows_repetitions():
    m = Model()
    x, y, z = m.int_vector("x", 3, 0, 2)
    count = m.nvalue([x, y, z, x], excluded=[0])
    assert (count.lb, count.ub) == (0, 2)
    m &= count == 2
    assert m.solve(assumptions=[x == 1, y == 1, z == 2]).ok
    assert not m.solve(assumptions=[x == 0, y == 1, z == 1]).ok


def test_open_gcc_forced_count_preserves_escape_and_negative_branch():
    m = Model()
    x, y = m.int("x", 0, 1), m.int("y", 1, 2)
    flag = m.bool()
    m &= m.gcc([x, y], [0, 1], [1, 0]).iff(flag)
    for a, b, bit in product((0, 1), (1, 2), (False, True)):
        result = m.solve(assumptions=[x == a, y == b, flag if bit else ~flag])
        assert result.ok == (bit == (a == 0 and b == 2))

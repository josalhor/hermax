from itertools import product
from operator import eq, ge, gt, le, lt, ne

import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("exponent", [0, 1, 2, 3, 5])
def test_power_comparison_projection(binary, exponent):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x = model.int("x", -5, 5)
    power = model.power(x, exponent)
    comparisons = []
    for op, cut in product((eq, ne, lt, le, gt, ge), (-126, -8, -1, 0, 1, 8, 25, 26, 125)):
        flag = model.bool()
        model &= op(power, cut).iff(flag)
        comparisons.append((flag, op, cut))
    assert power._realized is None
    for v in range(-5, 6):
        result = model.solve(assumptions=[x == v])
        assert result.ok and result[power] == v**exponent
        for flag, op, cut in comparisons:
            assert result[flag] == op(v**exponent, cut)
            assert not model.solve(
                assumptions=[
                    x == v,
                    ~flag if op(v**exponent, cut) else flag,
                ]
            ).ok


@pytest.mark.parametrize("binary", [False, True])
def test_power_objective_and_variable_comparison(binary):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x = model.int("x", -3, 3)
    y = model.int("y", 0, 35)
    square = model.power(x, 2)
    model &= square == y
    model.obj.set(2 * model.power(x, 3) + y)
    for value in range(-3, 4):
        result = model.solve(assumptions=[x == value])
        assert result.ok and result[y] == value**2
        assert result.cost == 2 * value**3 + value**2


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("remainder", [False, True])
def test_variable_division_definedness_projection(binary, remainder):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x = model.int("x", -5, 5)
    y = model.int("y", -3, 3)
    operation = model.trunc_mod if remainder else model.trunc_div
    value = operation(x, y)
    flag = model.bool()
    c = value != 1
    model &= c.iff(flag)
    for a, b in product(range(-5, 6), range(-3, 4)):
        q = abs(a) // abs(b) * (-1 if (a < 0) != (b < 0) else 1) if b else 0
        correct = (a - b * q if remainder else q) if b else 0
        assumed = [x == a, y == b]
        answer = model.solve(assumptions=assumed)
        assert answer.ok and answer[value.defined] == bool(b) and answer[value.value] == correct
        expected = b != 0 and correct != 1
        assert answer[flag] == expected
        assert not model.solve(assumptions=[*assumed, ~flag if expected else flag]).ok


def test_partial_element_projection_and_alias_coordinates():
    model = Model()
    row = model.int("row", -1, 2)
    col = model.int("col", -1, 2)
    x = model.int("x", -2, 2)
    flag = model.bool()
    lookup = model.nd_element([[x, -1], [1, x]], [row, col])
    model &= (lookup == x).iff(flag)
    model.obj.set(lookup.value)
    for i, j, v in product(range(-1, 3), range(-1, 3), range(-2, 3)):
        valid = 0 <= i < 2 and 0 <= j < 2
        expected = ((v, -1), (1, v))[i][j] if valid else 0
        used = valid and expected == v
        assumptions = [row == i, col == j, x == v]
        result = model.solve(assumptions=assumptions)
        assert result.ok and result.cost == expected and result[flag] == used
        assert not model.solve(assumptions=[*assumptions, ~flag if used else flag]).ok


@pytest.mark.parametrize("successors", [False, True])
def test_circuit_reification_projects_invalid_inputs_and_subtours(successors):
    model = Model()
    guard = model.bool()
    size = 4
    if successors:
        xs = [model.int(f"x{i}", -1, size - 1) for i in range(size)]
        constraint = model.circuit(xs)
        instances = product(range(-1, size), repeat=size)

        def selected(values):
            return dict(enumerate(values))

        def assumptions(values):
            return [model._lit_to_dimacs(x == v) for x, v in zip(xs, values)]

        # Allocate equality definitions before bootstrapping the oracle solver.
        for x in xs:
            for v in range(-1, size):
                x == v
    else:
        edges = [(i, j) for i in range(size) for j in range(size) if i != j] + [(0, 0)]
        a, b = [model.bool() for _ in range(2)]
        signals = [model.bool() for _ in edges[3:]]
        literals = [a, ~a, b, *signals]
        constraint = model.circuit_arcs((u, v, literal) for (u, v), literal in zip(edges, literals))
        instances = product((False, True), repeat=len(signals) + 2)

        def selected(values):
            a_bit, b_bit, *other = values
            active = [edge for edge, yes in zip(edges, [a_bit, not a_bit, b_bit, *other]) if yes]
            return dict(active) if len(active) == size else {}

        def assumptions(values):
            return [x.id if v else -x.id for x, v in zip([a, b, *signals], values)]

    model &= constraint.iff(guard)
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        for inputs in instances:
            successor = selected(inputs)
            node, visited = 0, set()
            while node in successor and node not in visited:
                visited.add(node)
                node = successor[node]
            expected = len(visited) == size and node == 0
            literals = assumptions(inputs)
            assert solver.solve(assumptions=[*literals, guard.id if expected else -guard.id])
            assert not solver.solve(assumptions=[*literals, -guard.id if expected else guard.id])


def test_pairwise_optional_no_overlap_projection():
    model = Model()
    x, y = [model.int(name, 0, 3) for name in "xy"]
    length = model.int("d", -1, 2)
    a, b, guard = [model.bool() for _ in range(3)]
    relation = model.no_overlap([x, y], [length, 1], presence=[a, b], backend="pairwise")
    model &= relation.iff(guard)
    vals = [
        (j, k, d, x == j, y == k, length == d)
        for j, k, d in product(range(4), range(4), range(-1, 3))
    ]
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        for i, j, d, s, t, l in vals:
            base = [model._lit_to_dimacs(lit) for lit in (s, t, l)]
            for p, q in product((False, True), repeat=2):
                valid = (not p or d >= 0) and (not (p and q) or d == 0 or i + d <= j or j + 1 <= i)
                assumptions = [*base, a.id if p else -a.id, b.id if q else -b.id]
                assert solver.solve(assumptions=[*assumptions, guard.id if valid else -guard.id])
                assert not solver.solve(
                    assumptions=[*assumptions, -guard.id if valid else guard.id]
                )


def test_short_table_omits_subsumed_wildcard_rows():
    from hermax.model import STAR

    m = Model()
    x, y, z = [m.int(name, 0, 9) for name in "xyz"]
    warm = m.short_table([x, y, z], allowed=[(1, STAR, STAR), (1, 5, 9), (1, STAR, 2)])
    assert len(tuple(warm.iter_enforcement_dimacs())) == 1


def test_binary_power_of_two_division_uses_existing_bits():
    model = Model()
    model.set_integer_binary_threshold(2)
    x = model.int("x", 0, 29)
    old = model.to_cnf()
    quotient = model.trunc_div(x, 8)
    remainder = model.trunc_mod(x, -8)
    new = model.to_cnf()
    assert new.nv == old.nv and list(old.clauses) == list(new.clauses)
    model.obj.set(quotient + remainder)
    for i in range(30):
        result = model.solve(assumptions=[x == i])
        assert result[quotient] == i // 8 and result[remainder] == i % 8


def test_nested_power_specializes_without_materializing():
    model = Model()
    x = model.int("x", -5, 5)
    powered = (x**3) ** 2
    model &= powered <= 64
    assert powered._realized is None
    assert model.solve(assumptions=[x == -2]).ok
    assert not model.solve(assumptions=[x == 3]).ok


@pytest.mark.parametrize("exclude", [(), (0,)])
def test_nvalue_specializations_avoid_generic_count(exclude):
    model = Model()
    xs = [model.int(f"x{i}", 0, 2) for i in range(3)]
    flags = [model.bool() for _ in range(4)]
    nvalue = model.nvalue(xs, excluded=exclude)
    for constraint, flag in zip((nvalue == 1, nvalue <= 1, nvalue >= 3, nvalue != 1), flags):
        model &= constraint.iff(flag)
    for values in product(range(3), repeat=3):
        n = len(set(values) - set(exclude))
        wanted = [n == 1, n <= 1, n >= 3, n != 1]
        assignments = [x == v for x, v in zip(xs, values)]
        result = model.solve(assumptions=assignments)
        assert result.ok and [result[flag] for flag in flags] == wanted
        for flag, yes in zip(flags, wanted):
            assert not model.solve(assumptions=[*assignments, ~flag if yes else flag]).ok
    assert nvalue._pb is None


def test_regular_reification_uses_all_nondeterministic_paths():
    model = Model()
    x, y = [model.int(name, 0, 1) for name in "xy"]
    flag = model.bool()
    c = model.regular([x, y], [(0, 0, 1), (0, 0, 2), (1, 0, 3), (2, 0, 4), (2, 1, 4)], 0, [4])
    model &= c.iff(flag)
    for a, b in product((0, 1), repeat=2):
        assert model.solve(assumptions=[x == a, y == b, flag if a == 0 else ~flag]).ok
        assert not model.solve(assumptions=[x == a, y == b, ~flag if a == 0 else flag]).ok

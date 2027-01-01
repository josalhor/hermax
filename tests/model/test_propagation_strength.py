"""Propagation guarantees of compact negated and layered encodings."""

import random

import pytest
from pysat.solvers import Solver

from hermax.model import Model


def _propagate(model, constraint, atoms, queries=()):
    """Unit propagate atoms. All literals are requested before the export."""
    model.set_preprocessing(False)
    dims = [model._lit_to_dimacs(atom) for atom in atoms]
    wanted = [model._lit_to_dimacs(atom) for atom in queries]
    model &= constraint
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        consistent, implied = solver.propagate(assumptions=dims)
    return consistent, [dim in implied for dim in wanted]


def _fix(xs, values):
    return [atom for x, value in zip(xs, values) for atom in x._exact_value_atoms(value)]


@pytest.mark.parametrize("size", [4, 9, 10, 16])
@pytest.mark.parametrize("backend", ["auto", "bipartite"])
def test_negated_all_different_rejects_distinct_values(size, backend):
    model = Model()
    xs = model.int_vector("x", size, 0, size + 2)
    values = random.Random(size).sample(range(size + 3), size)
    negated = ~xs.all_different(backend=backend)
    assert _propagate(model, negated, _fix(xs, values))[0] is False


@pytest.mark.parametrize("size", [4, 12])
def test_negated_all_different_prunes_the_last_pair(size):
    model = Model()
    xs = model.int_vector("x", size, 0, size + 5)
    # Items 2.. take distinct high values. Only the first two can collide.
    atoms = [xs[0] <= 4, xs[1] >= 2, xs[1] <= 6, *_fix(list(xs)[2:], range(7, size + 5))]
    queries = [xs[0] >= 2, xs[1] <= 4]
    negated = ~xs.all_different(backend="bipartite")
    assert _propagate(model, negated, atoms, queries) == (True, [True, True])


@pytest.mark.parametrize("size", [10, 13])
def test_shared_value_collision_semantics(size):
    rng = random.Random(size)
    model = Model()
    bounds = [(lo, lo + rng.randint(0, 6)) for lo in (rng.choice([0, 2, 40]) for _ in range(size))]
    xs = model.vector([model.int(f"x{i}", *pair) for i, pair in enumerate(bounds)])
    flag = model.bool("flag")
    rows = [[rng.randint(*pair) for pair in bounds] for _ in range(60)]
    atoms = [[model._lit_to_dimacs(atom) for atom in _fix(xs, row)] for row in rows]
    model &= (~xs.all_different(backend="bipartite")).only_if(flag)
    with Solver(bootstrap_with=model.to_cnf().clauses) as solver:
        for row, fixed in zip(rows, atoms):
            collides = len(set(row)) < size
            assert solver.solve(assumptions=[*fixed, flag.id]) is collides
            assert solver.solve(assumptions=[*fixed, -flag.id])


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("size", [3, 6])
@pytest.mark.parametrize("values", ["equal", "excluded", "single", "different"])
def test_reified_all_equal_except_is_decided_by_fixed_inputs(threshold, size, values):
    row = {
        "equal": [0, *[5] * (size - 1)],
        "excluded": [0] * size,
        "single": [0] * (size - 1) + [7],
        "different": [0, *[5] * (size - 2), 9],
    }[values]
    model = Model()
    model.set_integer_binary_threshold(threshold)
    xs = model.int_vector("x", size, 0, 40)
    flag = model.bool("flag")
    wanted = ~flag if values == "different" else flag
    constraint = model.all_equal_except(xs).iff(flag)
    assert _propagate(model, constraint, _fix(xs, row), [wanted]) == (True, [True])


@pytest.mark.parametrize("fixed", [0, 1])
def test_negated_all_equal_except_prunes_the_last_pair(fixed):
    model = Model()
    xs = model.int_vector("x", 3, 0, 40)
    atoms = [*_fix([xs[fixed], xs[2]], [5, 0]), xs[1 - fixed] >= 5]
    negated = ~model.all_equal_except(xs)
    assert _propagate(model, negated, atoms, [xs[1 - fixed] >= 6]) == (True, [True])


@pytest.mark.parametrize("kind", ["regular", "mdd"])
def test_automaton_detects_dead_branches_before_the_input_is_fixed(kind):
    model = Model()
    xs = model.int_vector("x", 3, 0, 2)
    # The outer inputs must match, for any middle value shifting the state.
    if kind == "regular":
        edges = [("s", v, (1, v)) for v in range(3)]
        edges += [((1, a), v, (2, (a + v) % 3)) for a in range(3) for v in range(3)]
        edges += [((2, a), a, "t") for a in range(3)]
        constraint = model.regular(xs, edges, "s", ["t"])
        outer, last = xs[0], xs[2]
    else:
        edges = [("s", v, (1, v)) for v in range(3)]
        edges += [((1, a), v, (2, (a + v) % 3)) for a in range(3) for v in range(3)]
        edges += [((2, a), a, "t") for a in range(3)]
        constraint = model.mdd(xs, edges, "s")
        outer, last = xs[2], xs[0]
    # One outer value and two middle values leave two of the three states.
    atoms = [*_fix([outer], [0]), xs[1] <= 1]
    impossible = last == (2 if kind == "regular" else 1)
    assert _propagate(model, constraint, atoms, [~impossible]) == (True, [True])


@pytest.mark.parametrize("divisor", [2, 3, 5])
def test_truncated_quotient_thresholds_match_the_dividend(divisor):
    def quotient(value):
        return abs(value) // divisor * (1 if value >= 0 else -1)

    for level in range(quotient(-11) + 1, quotient(11) + 1):
        cut = min(value for value in range(-11, 12) if quotient(value) >= level)
        for source_fixed in (False, True):
            for positive in (False, True):
                model = Model()
                x = model.int("x", -11, 11)
                q = model.trunc_div(x, divisor)
                atoms = [x >= cut, q >= level] if positive else [x < cut, q < level]
                given, implied = atoms if source_fixed else reversed(atoms)
                assert _propagate(model, x <= 11, [given], [implied]) == (True, [True])


def test_truncated_quotient_needs_no_remainder():
    model = Model()
    model.trunc_div(model.int("x", -9, 9), 4)
    model.to_cnf()
    assert model._top_id() == 18 + 4


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("gated", [False, True])
def test_element_bounds_propagate_before_the_index(partial, gated):
    def build():
        model = Model()
        xs = model.int_vector("x", 4, 0, 9)
        index = model.int("i", 0, 3)
        y = model.int("y", 0, 9)
        flag = model.bool("flag")
        formula = (model.element(xs, index) if partial else xs[index]) == y
        return model, xs, y, flag, formula.iff(flag) if gated else formula

    model, xs, y, flag, formula = build()
    atoms = [x >= 3 + i for i, x in enumerate(xs)] + [x <= 7 for x in xs] + [flag]
    assert _propagate(model, formula, atoms, [y >= 3, y <= 7]) == (True, [True, True])

    model, xs, y, flag, formula = build()
    atoms = [x >= 5 for x in list(xs)[1:]] + [y <= 4, flag]
    assert _propagate(model, formula, atoms, [xs[0] <= 4]) == (True, [True])


@pytest.mark.parametrize("value", [False, True])
def test_bool_element_indicator_follows_unanimous_entries(value):
    model = Model()
    flags = model.bool_vector("b", 4)
    index = model.int("i", 1, 3)
    flag = model.bool("flag")
    formula = flags[index].iff(flag)
    atoms = [lit if value else ~lit for lit in list(flags)[1:]]
    assert _propagate(model, formula, atoms, [flag if value else ~flag]) == (True, [True])


def test_integer_equality_has_one_shared_literal():
    model = Model()
    x, y = model.int("x", 0, 5), model.int("y", 0, 5)
    assert x._eq_indicator(y) is y._eq_indicator(x)
    assert x._neq_indicator(y) is ~y._eq_indicator(x)
    terms = model.count_equal([x], y).terms
    assert [term.literal for term in terms] == [x._eq_indicator(y)]


@pytest.mark.parametrize("seed", range(30))
@pytest.mark.parametrize("gated", [False, True])
def test_table_values_are_arc_consistent(seed, gated):
    rng = random.Random(seed)
    model = Model()
    domains = [range(4), (False, True), ("a", "b", "c"), range(-1, 2)]
    rows = {tuple(rng.choice(domain) for domain in domains) for _ in range(8)}
    items = [
        model.int("x", 0, 3),
        model.bool("b"),
        model.enum("e", domains[2]),
        model.int("y", -1, 1),
    ]
    flag = model.bool("flag")

    def atom(column, value):
        if column == 1:
            return items[1] if value else ~items[1]
        return items[column] == value

    removed = {(i, v) for i, d in enumerate(domains) for v in d if rng.random() < 0.25}
    live = [row for row in rows if not any(cell in removed for cell in enumerate(row))]
    # Runs of unlisted integers share one interval clause, not a literal each.
    cells = sorted({cell for row in rows for cell in enumerate(row)}, key=str)
    table = model.table(items, allowed=sorted(rows))
    consistent, implied = _propagate(
        model,
        table.only_if(flag) if gated else table,
        [flag, *(~atom(*cell) for cell in removed)],
        [~atom(*cell) for cell in cells],
    )
    assert consistent is bool(live)
    if live:
        assert implied == [all(row[i] != value for row in live) for i, value in cells]


@pytest.mark.parametrize("kind", ["product", "lookup"])
def test_selected_value_bounds_precede_the_selection(kind):
    model = Model()
    x, z = model.int("x", 0, 9), model.int("z", 0, 9)
    if kind == "product":
        out = model.product(model.bool("b"), x)
        atoms = [x <= 3]
    else:
        i, j = model.int("i", 0, 1), model.int("j", 0, 1)
        out = model.nd_element([[x, z], [z, x]], (i, j)).value
        atoms = [x <= 3, z <= 2]
    assert _propagate(model, x >= 0, atoms, [out <= 3]) == (True, [True])


@pytest.mark.parametrize("kind", ["max", "min"])
def test_binary_extreme_shares_unanimous_bits(kind):
    model = Model()
    model.set_integer_binary_threshold(2)
    xs = model.int_vector("x", 3, 0, 15)
    out = getattr(model, kind)(xs)
    high = kind == "min"
    atoms = [x >= 8 if high else x <= 7 for x in xs]
    query = out >= 8 if high else out <= 7
    assert _propagate(model, xs[0] >= 0, atoms, [query]) == (True, [True])

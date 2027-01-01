"""Check both polarities of globals over the original inputs."""

from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.fixture(params=[False, True], ids=["ladder", "binary"])
def model(request):
    m = Model()
    m.set_integer_binary_threshold(2 if request.param else None)
    return m


def check_projection(m, inputs, constraint, oracle):
    output = m.bool()
    m &= constraint.iff(output)
    domains = [range(x.lb, x.ub + 1) for x in inputs]
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in product(*domains):
            fixed = [
                m._lit_to_dimacs(lit)
                for x, v in zip(inputs, values)
                for lit in x._exact_value_atoms(v)
            ]
            for expected in [True, False]:
                result = solver.solve(assumptions=fixed + [output.id if expected else -output.id])
                assert result == (oracle(*values) == expected), (values, expected)


@pytest.mark.parametrize("backend", ["time", "task", "pairwise", "auto"])
def test_optional_ends(model, backend):
    m = model
    s, d, e = m.int("s", 0, 2), m.int("d", -1, 2), m.int("e", 0, 4)
    present, gate = m.bool(), m.bool()
    relation = m.no_overlap(
        [s, 1, 0], [d, 1, d], ends=[e, 2, 20], presence=[present, True, False], backend=backend
    )

    def valid(start, duration, end, active, enabled):
        return (
            not enabled
            or not active
            or (
                duration >= 0
                and start + duration == end
                and (duration == 0 or end <= 1 or start >= 2)
            )
        )

    check_projection(m, [s, d, e, m.as_int(present), m.as_int(gate)], relation.only_if(gate), valid)


def test_variable_load_guard_equivalence(model):
    m = model
    x = m.int("x", -1, 2)
    guard = m.bool()
    relation = m.cumulative([0, 1], [x, 1], [1, 1], 1)
    check_projection(
        m,
        [x, m.as_int(guard)],
        relation.only_if(guard),
        lambda d, enabled: not enabled or 0 <= d <= 1,
    )


def test_element_alias_and_invalid_index(model):
    m = model
    x, i = m.int("x", 0, 2), m.int("i", -1, 2)
    relation = m.element([x, 2], i) == x
    check_projection(m, [x, i], ~relation, lambda v, idx: not (idx == 0 or idx == 1 and v == 2))


def test_repeated_reservoir_times_and_complementary_presence(model):
    m = model
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    p = m.bool()
    relation = m.reservoir([x, x, y], [1, -1, 2], 0, 2, presence=[p, ~p, True])
    check_projection(m, [x, y, m.as_int(p)], relation, lambda a, b, flag: not flag and b <= a)


def test_constants_and_adjacent_transitions(model):
    m = model
    x = m.int("x", -1, 3)
    arcs = [(0, 1, 1), (1, 0, 2), (1, 1, 2), (1, 2, 2)]
    m &= m.regular([1, x], arcs, 0, [2])
    m &= m.mdd([1, x], arcs, 0)
    m &= m.precedence([1, x], [1, 2])
    m &= m.table([True, 1, x], allowed=[[True, 1, 2], [False, 1, 1]])
    m &= m.min([x, 1, x == 2, x // 2]) == 1
    assert m.solve()[x] == 2
    m &= x == 1
    assert not m.solve().ok


def test_unposted_ends_and_validation(model):
    m = model
    x = m.int("x", 0, 2)
    with pytest.raises(ValueError, match="one end"):
        m.cumulative([x], [1], [1], 1, ends=[])
    constraint = m.cumulative([x], [1], [1], 1, ends=[0])
    m &= x == 2
    assert m.solve().ok
    m &= ~~constraint
    assert not m.solve().ok


def test_reservoir_carries_level_across_separated_windows(model):
    m = model
    x, y = m.int("x", -2, 0), m.int("y", 8, 10)
    p = m.bool()
    relation = m.reservoir(
        [-2, -1, 0, x, 8, 9, 10, y],
        [1, 1, 1, -2, -1, -1, -1, 2],
        -1,
        2,
        presence=[True, p, True, True, True, p, True, True],
    )

    def valid(a, b, active):
        events = [(-2, 1), (-1, active), (0, 1), (a, -2), (8, -1), (9, -active), (10, -1), (b, 2)]
        return all(-1 <= sum(d for t, d in events if t <= tick) <= 2 for tick, _ in events)

    check_projection(m, [x, y, m.as_int(p)], relation, valid)


def test_regular_reuses_label_gate_across_repeated_positions(model):
    m = model
    x = m.int("x", 0, 2)
    edges = [(0, 0, 0), (0, 2, 0)]
    check_projection(m, [x], m.regular([x, x], edges, 0, [0]), lambda v: v != 1)


def test_regular_complete_selector_partition(model):
    m = model
    x, y = m.int_vector("x", 2, 0, 2)
    edges = [(0, v, v + 1) for v in range(3)] + [(v + 1, v, 4) for v in range(3)]
    check_projection(m, [x, y], m.regular([x, y], edges, 0, [4]), lambda a, b: a == b)


def test_element_repeated_axis_uses_shorter_dimension(model):
    m = model
    i, x = m.int("i", -1, 3), m.int("x", -1, 1)
    lookup = m.nd_element([[x, 7, 7], [7, -2, 7]], [i, i])
    check_projection(m, [i, x], lookup != 0, lambda j, v: j == 1 or (j == 0 and v != 0))


def test_element_identical_slices_still_require_valid_indices(model):
    m = model
    i, j = m.int_vector("i", 2, -1, 2)
    lookup = m.nd_element([[3, -2], [3, -2]], [i, j])
    check_projection(m, [i, j], lookup.value == 0, lambda a, b: not (0 <= a < 2 and 0 <= b < 2))


def test_repeated_exception_and_inverse_with_forced_pair(model):
    m = model
    x, y = m.int_vector("v", 2, -1, 2)
    check_projection(
        m, [x, y], m.all_different_except([x, x, y], [-1, 2]), lambda a, b: a in (-1, 2)
    )
    check_projection(m, [x, y], m.inverse([x, 0], [1, y]), lambda a, b: a == 1 and b == 0)


def test_inverse_with_holes_in_supported_rows(model):
    xs = list(model.int_vector("x", 4, 0, 3))
    ys = [model.int(f"y{i}", lo, lo + 1) for i, lo in enumerate((0, 2, 0, 2))]
    check_projection(
        model,
        xs + ys,
        model.inverse(xs, ys),
        lambda *v: all(v[4 + j] == i for i, j in enumerate(v[:4])),
    )


def test_pairwise_windows_use_maximum_duration_and_allow_touching(model):
    d = model.int("d", 0, 4)
    s = model.int("s", 1, 3)
    relation = model.no_overlap([4, s, 9], [2, d, 1], backend="pairwise")
    check_projection(model, [s, d], relation, lambda start, duration: start + duration <= 4)


def test_among_large_descending_range(model):
    x = model.int("x", -2, 2)
    count = model.among([x, x], range(10**12, -1, -1))
    check_projection(model, [x], count == 2, lambda v: v >= 0)


@pytest.mark.parametrize("excluded", [(), (-3, -1, -1, 2, 8), (0, 1, 2), (-10, 10)])
@pytest.mark.parametrize("kind", ["all_equal_except", "all_different_except"])
def test_exception_interval_intake_preserves_projection(model, excluded, kind):
    m = model
    xs = [m.int("a", -2, 1), m.int("b", 0, 2), m.int("c", -1, 2)]

    def valid(*values):
        kept = [v for v in values if v not in excluded]
        if kind == "all_equal_except":
            return len(set(kept)) <= 1
        return len(set(kept)) == len(kept)

    check_projection(m, xs, getattr(m, kind)(xs, excluded=excluded), valid)


@pytest.mark.parametrize("values", [(-2, -1, 0, 1, 2), (-2, 0, 2), (0, 0, -1)])
@pytest.mark.parametrize("closed", [False, True])
def test_gcc_interval_count_intake_preserves_projection(model, values, closed):
    m = model
    xs = [m.int("a", -2, 0), m.int("b", 0, 2)]
    counts = [m.int(f"count{i}", 0, 2) for i in range(len(values))]

    def valid(*assignment):
        items = assignment[:2]
        return (not closed or all(v in values for v in items)) and all(
            c == items.count(v) for v, c in zip(values, assignment[2:])
        )

    check_projection(m, xs + counts, m.gcc(xs, values, counts, closed=closed), valid)


@pytest.mark.parametrize("minimum,maximum", [(0, 1), (-1, 0), (-1, 1)])
def test_dense_reservoir_windows_preserve_projection(model, minimum, maximum):
    m = model
    a, b = m.int("a", -1, 1), m.int("b", 0, 2)
    p = m.bool()
    relation = m.reservoir(
        [a, b, -1, 0, 1, 2],
        [2, -2, -1, 1, -1, 1],
        minimum,
        maximum,
        presence=[p, True, True, ~p, True, p],
    )

    def valid(av, bv, active):
        events = [(av, 2 * active), (bv, -2), (-1, -1), (0, 1 - active), (1, -1), (2, active)]
        return all(
            minimum <= sum(d for t, d in events if t <= tick) <= maximum for tick, _ in events
        )

    check_projection(m, [a, b, m.as_int(p)], relation, valid)

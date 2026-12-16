from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.model import Model, STAR
from hermax.model.compilation.circuit import ExactCircuit


def check_reified(model, constraint, valuations, *, mode):
    """Project the archived CNF onto original variables and the guard."""
    guard = model.bool()
    if mode == "iff":
        model &= constraint.iff(guard)
    elif mode == "positive":
        model &= constraint.only_if(guard)
    elif mode == "negative":
        model &= constraint.implies(guard)
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        for inputs, expected in valuations:
            for enabled in (False, True):
                allowed = (
                    enabled == expected
                    if mode == "iff"
                    else not enabled or expected
                    if mode == "positive"
                    else enabled or not expected
                )
                assert (
                    solver.solve(assumptions=[*inputs, guard.id if enabled else -guard.id])
                    == allowed
                )


@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
def test_boolean_globals_modes_and_aliases(mode):
    for which in ("empty xor", "short xor", "long xor", "ite", "constant ite"):
        model = Model()
        signals = [model.bool() for _ in range(5)]
        a, b, c, d, e = signals
        if which == "empty xor":
            constraint = model.xor([])
            fn = lambda *bits: False
        elif which == "short xor":
            constraint = model.xor([a, a, ~b, a, c, True, False])
            fn = lambda a, b, c, d, e: a ^ b ^ c
        elif which == "long xor":
            constraint = model.xor(signals)
            fn = lambda *bits: bool(sum(bits) % 2)
        elif which == "ite":
            constraint = model.ite(a, b, c)
            fn = lambda a, b, c, d, e: b if a else c
        else:
            constraint = model.ite(~a, a, True)
            fn = lambda a, b, c, d, e: a
        valuations = [
            ([x.id if bit else -x.id for x, bit in zip(signals, values)], fn(*values))
            for values in product((False, True), repeat=5)
        ]
        if which in ("long xor", "ite"):
            with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
                assert all(solver.solve(assumptions=inputs) for inputs, _ in valuations)
        check_reified(model, constraint, valuations, mode=mode)


def test_exact_gates_share_normalized_definitions():
    model = Model()
    c, a, b = [model.bool() for _ in range(3)]
    with ExactCircuit(model, shared=True) as circuit:
        parity = circuit.xor2(a, b)
        mux = circuit.ite(c, a, b)
    with ExactCircuit(model, shared=True) as circuit:
        assert circuit.xor2(b, ~a) is ~parity
        assert circuit.ite(~c, b, a) is mux
        assert circuit.ite(c, True, False) is c
    cnf = model.to_cnf()
    assert len(cnf.clauses) == 8
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for sc, sa, sb in product((False, True), repeat=3):
            values = [sc, sa, sb, sa ^ sb, sa if sc else sb]
            assumptions = [
                model._lit_to_dimacs(x if val else ~x)
                for x, val in zip((c, a, b, parity, mux), values)
            ]
            assert solver.solve(assumptions=assumptions)
            for i in (3, 4):
                assert not solver.solve(
                    assumptions=[-x if j == i else x for j, x in enumerate(assumptions)]
                )


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("backend", ["auto", "threshold", "indicator"])
def test_among_and_count_objective_and_reification(binary, backend):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x, y = [model.int(name, -2, 2) for name in ("x", "y")]
    values = [-1, 0, 0, 2, 400]
    expression = model.among([x, y, x, 0, False], values, backend=backend)
    count = model.count_equal([x, y, x, 0, False], y)
    assert model.among([x, y], []).constant == 0
    assert model.among([x, y, x], range(-2, 3)).constant == 3
    assert model.count_equal([], 42).constant == 0
    baked = [
        (
            x == a,
            y == b,
            int(a in values) * 2 + int(b in values) + 2,
            2 * (a == b) + 1 + 2 * (b == 0),
        )
        for a, b in product(range(-2, 3), repeat=2)
    ]
    model.obj.set(expression + count)
    for a, b, amount, matches in baked:
        solution = model.solve(assumptions=[a, b])
        assert solution.ok and solution.cost == amount + matches
        assert solution[expression] == amount and solution[count] == matches
    model.obj.set(0)
    check_reified(
        model,
        expression == 3,
        [
            ([model._lit_to_dimacs(a), model._lit_to_dimacs(b)], amount == 3)
            for a, b, amount, _ in baked
        ],
        mode="iff",
    )


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
def test_inverse_projects_out_of_range_and_repeated_values(binary, mode):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x, y, z, w = [model.int(name, -1, 2) for name in "xyzw"]
    constraint = model.inverse([x, y], [z, w])
    valuations = []
    for assignment in product(range(-1, 3), repeat=4):
        forward, reverse = assignment[:2], assignment[2:]
        expected = all(0 <= j < 2 and reverse[j] == i for i, j in enumerate(forward))
        valuations.append(
            (
                [model._lit_to_dimacs(var == val) for var, val in zip((x, y, z, w), assignment)],
                expected,
            )
        )
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        assert all(solver.solve(assumptions=inputs) for inputs, _ in valuations)
    check_reified(model, constraint, valuations, mode=mode)


@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
def test_short_table_sparse_rows_and_aliases(mode):
    model = Model()
    x = model.int("x", -1, 2)
    b = model.bool()
    constraint = model.short_table(
        [x, b, x],
        allowed=[
            (0, STAR, STAR),
            (STAR, True, 2),
            (0, STAR, STAR),
            (99, True, STAR),
            (1, True, 0),
        ],
    )
    check_reified(
        model,
        constraint,
        [
            ([model._lit_to_dimacs(x == a), b.id if bv else -b.id], a == 0 or a == 2 and bv)
            for a, bv in product(range(-1, 3), (False, True))
        ],
        mode=mode,
    )


def test_short_table_all_wildcards_accept_mixed_columns():
    model = Model()
    x = model.int("x", -2, 2)
    b = model.bool()
    c = model.short_table([x, b], allowed=[(0, False), (STAR, STAR)])
    assert not list(c.iter_enforcement_dimacs())
    flag = model.bool()
    model &= model.short_table([x, b], allowed=[(0, STAR)]).iff(flag)
    model.obj.add(~flag, weight=3)
    assert model.solve(assumptions=[x == 0]).cost == 0
    assert model.solve(assumptions=[x == 1]).cost == 3


@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
def test_gcc_and_order_wrappers(mode):
    for kind in ("gcc", "all_equal", "strict", "lex"):
        model = Model()
        x, y = [model.int(name, -1, 2) for name in "xy"]
        if kind == "gcc":
            constraint = model.gcc([x, y, 1], [1, 0], [2, 1], closed=True)
            correct = lambda a, b: sorted((a, b)) == [0, 1]
        elif kind == "all_equal":
            constraint = model.all_equal([x, y, 0])
            correct = lambda a, b: a == b == 0
        elif kind == "strict":
            constraint = model.decreasing([x, y, 0], strict=True)
            correct = lambda a, b: a > b > 0
        else:
            constraint = model.lex_chain([[x, 0], [y, 1]], strict=True)
            correct = lambda a, b: a <= b
        check_reified(
            model,
            constraint,
            [
                ([model._lit_to_dimacs(x == a), model._lit_to_dimacs(y == b)], correct(a, b))
                for a, b in product(range(-1, 3), repeat=2)
            ],
            mode=mode,
        )


@pytest.mark.parametrize("binary", [False, True])
def test_successor_circuit_guards_and_sparse_domains(binary):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x = model.int("x", -1, 2)
    y = model.int("y", 0, 2)
    guard = model.bool()
    model &= model.circuit([x, y, 0]).only_if(guard)
    selectors = [
        ([model._lit_to_dimacs(x == a), model._lit_to_dimacs(y == b)], (a, b) == (1, 2))
        for a, b in product(range(-1, 3), range(3))
    ]
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        for inputs, expected in selectors:
            assert solver.solve(assumptions=[-guard.id, *inputs])
            assert solver.solve(assumptions=[guard.id, *inputs]) == expected


@pytest.mark.parametrize("width", [1, 4, 33])
@pytest.mark.parametrize("binary", [False, True])
def test_distinct_value_counts_with_exclusions(width, binary):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x, y = [model.int(name, 0, width) for name in "xy"]
    count = model.nvalue([x, y, x, 0, 0, 0, 0, 0], excluded=[0, 0, 50])
    model.obj.set(count)
    domain = range(width + 1) if width < 10 else (0, 1, width)
    for a, b in product(domain, repeat=2):
        solution = model.solve(assumptions=[x == a, y == b])
        assert solution.ok and solution.cost == len({a, b} - {0})
    assert model.nvalue([]).constant == 0
    assert model.nvalue([x, x]).constant == 1
    assert model.nvalue([0, 0, 1]).constant == 2


@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
@pytest.mark.parametrize("width", [1, 3])
def test_reservoir_counts_simultaneous_events_and_ignores_absent(mode, width):
    model = Model()
    x, y = [model.int(name, 0, width) for name in "xy"]
    present = model.bool()
    constraint = model.reservoir([x, y], [2, -2], 0, 1, presence=[present, True])
    values = [
        (
            [
                model._lit_to_dimacs(x == a),
                model._lit_to_dimacs(y == b),
                present.id if enabled else -present.id,
            ],
            enabled and a == b,
        )
        for a, b, enabled in product(range(width + 1), range(width + 1), (False, True))
    ]
    check_reified(model, constraint, values, mode=mode)


@pytest.mark.parametrize("descending", [False, True])
def test_indomain_accepts_large_contiguous_ranges_without_enumerating(descending):
    model = Model()
    model.set_integer_binary_threshold(2)
    x = model.int("x", -(10**8), 10**8)
    values = range(123, 10**20) if not descending else range(10**20, 122, -1)
    guard = model.bool()
    model &= x.is_in(values).iff(guard)
    for v, bit in product((x.lb, 122, 123, x.ub), (False, True)):
        assert model.solve(assumptions=[x == v, guard if bit else ~guard]).ok == (bit == (v >= 123))
    assert not list(x.is_in(range(x.lb, x.ub + 1)).iter_enforcement_dimacs())


@pytest.mark.parametrize("backend", ["time", "task"])
@pytest.mark.parametrize("mode", ["positive", "negative", "iff"])
@pytest.mark.parametrize("binary", [False, True])
def test_optional_cumulative_guarded_validity_and_event_load(backend, mode, binary):
    model = Model()
    if binary:
        model.set_integer_binary_threshold(2)
    x, y = [model.int(name, 0, 1) for name in "xy"]
    duration = model.int("d", -1, 2)
    demand = model.int("r", -1, 2)
    present = model.bool()
    c = model.cumulative(
        [x, y], [duration, 1], [demand, 1], 1, presence=[present, True], backend=backend
    )
    evaluations = []
    for a, b, d, r, p in product((0, 1), (0, 1), range(-1, 3), range(-1, 3), (False, True)):
        expected = not p or (
            d >= 0 and r >= 0 and all(r * (a <= t < a + d) + (b == t) <= 1 for t in range(4))
        )
        inputs = [
            model._lit_to_dimacs(item == val)
            for item, val in zip((x, y, duration, demand), (a, b, d, r))
        ]
        evaluations.append(([*inputs, present.id if p else -present.id], expected))
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        assert all(solver.solve(assumptions=row) for row, _ in evaluations)
    check_reified(model, c, evaluations, mode=mode)


def test_optional_no_overlap_absent_negative_and_zero_duration():
    model = Model()
    x = model.as_int(0)
    present = model.bool()
    impossible = model.no_overlap([x, x, x], [-1, 0, 1], presence=[present, True, True])
    check_reified(model, impossible, [([present.id], False), ([-present.id], True)], mode="iff")

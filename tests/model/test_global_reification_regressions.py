import itertools
import pytest
from pysat.solvers import Solver
from hermax.model import Model


@pytest.mark.parametrize("kind", ["equal", "different", "regular", "precedence", "mdd"])
@pytest.mark.parametrize("binary", [False, True])
def test_global_full_reification(kind, binary):
    m = Model()
    m.set_integer_binary_threshold(2 if binary else None)
    xs = [m.int("x" + str(i), 0, 2) for i in range(2)]
    if kind == "equal":
        c = m.all_equal_except(xs, [0, 99])
        oracle = lambda a: len(set(a) - {0}) <= 1
    elif kind == "different":
        c = m.all_different_except(xs, [0, 99])
        oracle = lambda a: a[0] != a[1] or a[0] == 0
    elif kind == "regular":
        c = m.regular(xs, [(s, v, (s + v) % 2) for s in range(2) for v in range(3)], 0, [0])
        oracle = lambda a: sum(a) % 2 == 0
    elif kind == "precedence":
        c = m.precedence(xs, [0, 1])
        oracle = lambda a: all(v != 1 or 0 in a[:i] for i, v in enumerate(a))
    else:
        c = m.mdd(xs, [("r", 0, "a"), ("r", 1, "a"), ("a", 2, "z")], "r")
        oracle = lambda a: a[0] in (0, 1) and a[1] == 2
    flag = m.bool()
    m &= c.iff(flag)
    atoms = [
        {v: [m._lit_to_dimacs(a) for a in x._exact_value_atoms(v)] for v in range(3)} for x in xs
    ]
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in itertools.product(range(3), repeat=2):
            fixed = [a for lookup, v in zip(atoms, values) for a in lookup[v]]
            for f in (False, True):
                assert solver.solve(assumptions=fixed + [flag.id if f else -flag.id]) == (
                    f == oracle(values)
                ), (kind, values, f)


@pytest.mark.parametrize("kind", ["equal", "different", "regular"])
def test_global_negation_under_gate(kind):
    m = Model()
    x = m.int("x", 0, 0)
    y = m.int("y", 0, 0)
    if kind == "equal":
        c = m.all_equal_except([x, y])
    elif kind == "different":
        c = m.all_different_except([x, y])
    else:
        c = m.regular([x, y], [(0, 0, 0)], 0, [0])
    flag, gate = m.bool(), m.bool()
    m &= c.only_if(gate).iff(flag)
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        assert not solver.solve(assumptions=[gate.id, -flag.id])
        assert not solver.solve(assumptions=[-gate.id, -flag.id])
        assert solver.solve(assumptions=[gate.id, flag.id])


def test_regular_nondeterministic_paths_and_unposted_constraint():
    m = Model()
    x = m.int("x", 0, 1)
    c = m.regular([x], [(0, 0, 1), (0, 0, 2), (0, 1, 1)], 0, [2])
    m &= x == 1
    assert m.solve().ok
    m &= c
    assert m.solve().status == "unsat"


@pytest.mark.parametrize("kind", ["equal", "different"])
def test_exclusions_outside_every_domain(kind):
    m = Model()
    xs = [m.int("a", 1, 2), m.int("b", 1, 2)]
    c = (m.all_equal_except if kind == "equal" else m.all_different_except)(xs, [99])
    m &= c
    m &= xs[0] == 1
    m &= xs[1] == (1 if kind == "equal" else 2)
    assert m.solve().ok


@pytest.mark.parametrize("first, expected", [(1, True), (0, False)])
def test_precedence_with_labels_missing_from_individual_domains(first, expected):
    model = Model()
    x = model.int("x", 0, 1)
    y = model.int("y", 2, 3)
    z = model.int("z", 4, 4)
    flag = model.bool("flag")
    model &= model.precedence([x, y, z], [1, 4]).iff(flag)
    model &= x == first

    assert model.solve(assumptions=[flag if expected else ~flag]).status == "sat"
    assert model.solve(assumptions=[~flag if expected else flag]).status == "unsat"


def test_exclusion_indicator_reuses_signed_literals_and_keeps_polarity():
    from hermax.model.globals.common import _excluded

    model = Model()
    x = model.int("x", 0, 63)
    alias = model.sum_var([x, model.as_int(1)])
    y = model.int("y", 0, 63)

    flag = _excluded(model, x, [0, 2])
    assert _excluded(model, x, [2, -1, 0, 2, 64]) is flag
    assert _excluded(model, alias, [1, 3]) is flag
    assert _excluded(model, x, [0, 3]) is not flag
    assert _excluded(model, y, [0, 2]) is not flag

    bit = model.bool()
    assert _excluded(model, model.as_int(bit), [0]) is ~bit
    assert _excluded(model, model.as_int(~bit), [0]) is bit


def test_exclusion_indicator_is_shared_across_reified_globals(monkeypatch):
    from hermax.model.globals import equality

    model = Model()
    xs = model.int_vector("x", 3, 0, 63)
    equal, different = model.bool("equal"), model.bool("different")
    original = equality._excluded
    flags = {}

    def record(model, x, values):
        flag = original(model, x, values)
        flags.setdefault(id(x), []).append(flag)
        return flag

    monkeypatch.setattr(equality, "_excluded", record)
    model &= model.all_different_except(xs, [0, 2]).iff(different)
    model &= model.all_equal_except(xs, [2, 0, 100]).iff(equal)
    model.compile()
    for x in xs[:2]:
        first, second = flags[id(x)]
        assert first is second

    for row in itertools.product(range(4), repeat=3):
        kept = [val for val in row if val not in (0, 2)]
        fixed = [x == val for x, val in zip(xs, row)]
        expected_equal = equal if len(set(kept)) <= 1 else ~equal
        expected_different = different if len(set(kept)) == len(kept) else ~different
        assert model.solve(assumptions=[*fixed, expected_equal, expected_different]).ok
        assert model.solve(assumptions=[*fixed, ~expected_equal]).status == "unsat"
        assert model.solve(assumptions=[*fixed, ~expected_different]).status == "unsat"


@pytest.mark.parametrize("kind", ["regular", "mdd"])
def test_repeated_automata_share_exact_state_definitions(kind):
    model = Model()
    xs = model.int_vector("xs", 4, 0, 1)
    flags = [model.bool(), model.bool()]
    edges = [(i, label, i + 1) for i in range(4) for label in (range(2) if i == 1 else (1,))]

    def build():
        return model.regular(xs, edges, 0, [4]) if kind == "regular" else model.mdd(xs, edges, 0)

    model &= build().iff(flags[0])
    count = len(model._pending_literal_defs)
    model &= build().iff(flags[1])
    assert len(model._pending_literal_defs) == count

    for row in itertools.product(range(2), repeat=4):
        fixed = [x == value for x, value in zip(xs, row)]
        holds = row[0] == row[2] == row[3] == 1
        signs = [flag if holds else ~flag for flag in flags]
        assert model.solve(assumptions=[*fixed, *signs]).status == "sat"
        assert model.solve(assumptions=[*fixed, signs[0], ~signs[1]]).status == "unsat"


@pytest.mark.parametrize("kind", ["regular", "mdd"])
def test_long_global_definition_chain_solves(kind):
    model = Model()
    size = 600
    xs = model.int_vector("xs", size, 0, 1)
    edges = [(i, 1, i + 1) for i in range(size)]
    constraint = (
        model.regular(xs, edges, 0, [size]) if kind == "regular" else model.mdd(xs, edges, 0)
    )
    model &= constraint

    assert model.solve().status == "sat"
    assert model.solve(assumptions=[xs[size // 2] == 0]).status == "unsat"


def test_repeated_precedence_reuses_prefix_definitions():
    model = Model()
    xs = model.int_vector("xs", 4, 0, 2)
    first, second = model.bool(), model.bool()

    model &= model.precedence(xs, [0, 1, 2]).iff(first)
    count = len(model._pending_literal_defs)
    model &= model.precedence(xs, [0, 1, 2]).iff(second)
    assert len(model._pending_literal_defs) == count

    for row in itertools.product(range(3), repeat=4):
        fixed = [x == value for x, value in zip(xs, row)]
        holds = all(
            value not in row or earlier in row[: row.index(value)]
            for earlier, value in [(0, 1), (1, 2)]
        )
        a, b = (first, second) if holds else (~first, ~second)
        assert model.solve(assumptions=[*fixed, a, b]).status == "sat"
        assert model.solve(assumptions=[*fixed, a, ~b]).status == "unsat"


@pytest.mark.parametrize("kind", ["regular", "mdd"])
def test_automata_factor_edges_with_shared_destination(kind):
    model = Model()
    xs = model.int_vector("xs", 3, 0, 4)
    flag = model.bool()
    edges = [(0, 0, 1), (1, 0, 2), (1, 1, 2), (1, 3, 2), (2, 4, 3)]
    constraint = model.regular(xs, edges, 0, [3]) if kind == "regular" else model.mdd(xs, edges, 0)
    model &= constraint.iff(flag)

    cnf = model.to_cnf()
    assert cnf.nv <= 18
    assert len(cnf.clauses) <= 27
    for row in itertools.product(range(5), repeat=3):
        fixed = [x == value for x, value in zip(xs, row)]
        holds = row[0] == 0 and row[1] in (0, 1, 3) and row[2] == 4
        expected = flag if holds else ~flag
        assert model.solve(assumptions=[*fixed, expected]).status == "sat"
        assert model.solve(assumptions=[*fixed, ~expected]).status == "unsat"


@pytest.mark.parametrize("kind", ["regular", "mdd"])
def test_factored_automaton_propagates_with_repeated_input(kind):
    model = Model()
    x = model.int("x", 0, 4)
    flag = model.bool()
    if kind == "regular":
        edges = [(0, 0, 1), (1, 0, 2), (1, 1, 2), (1, 3, 2)]
        constraint = model.regular([x, x], edges, 0, [2])
    else:
        edges = [(0, 0, 1), (0, 1, 1), (0, 3, 1), (1, 0, 2)]
        constraint = model.mdd([x, x], edges, 0)
    model &= constraint.iff(flag)

    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        feasible, propagated = solver.propagate(assumptions=[-flag.id])
        assert feasible
        assert model._lit_to_dimacs(x >= 1) in propagated


def test_all_equal_except_skips_activation_for_unexcludable_items():
    model = Model()
    xs = model.int_vector("xs", 4, 1, 4)
    gate = model.bool("gate")
    model &= model.all_equal_except(xs, [0, 99]).only_if(gate)

    cnf = model.to_cnf()
    assert cnf.nv <= 16
    assert len(cnf.clauses) <= 34
    assert model.solve(assumptions=[gate, xs[0] == 2, xs[1] == 2]).status == "sat"
    assert model.solve(assumptions=[gate, xs[0] == 2, xs[1] == 3]).status == "unsat"
    assert model.solve(assumptions=[~gate, xs[0] == 2, xs[1] == 3]).status == "sat"


def test_reified_all_equal_except_omits_constant_exclusion_witnesses():
    model = Model()
    xs = model.int_vector("xs", 4, 1, 4)
    flag = model.bool("flag")
    model &= model.all_equal_except(xs, [0, 99]).iff(flag)

    cnf = model.to_cnf()
    assert cnf.nv <= 22
    assert len(cnf.clauses) <= 95
    equal = [x == 2 for x in xs]
    unequal = [xs[0] == 2, xs[-1] == 3]
    assert model.solve(assumptions=[flag, *equal]).status == "sat"
    assert model.solve(assumptions=[~flag, *equal]).status == "unsat"
    assert model.solve(assumptions=[flag, *unequal]).status == "unsat"
    assert model.solve(assumptions=[~flag, *unequal]).status == "sat"


@pytest.mark.parametrize("binary", [False, True])
def test_reified_all_equal_except_detects_distinct_present_values(binary):
    model = Model()
    model.set_integer_binary_threshold(2 if binary else None)
    xs = model.int_vector("xs", 16, 0, 3)
    flag = model.bool("flag")
    model &= model.all_equal_except(xs, [0]).iff(flag)

    conflict = [model._lit_to_dimacs(xs[0] == 1), model._lit_to_dimacs(xs[-1] == 2)]
    no_conflict = [x == (0 if i % 2 else 1) for i, x in enumerate(xs)]
    cnf = model.to_cnf()
    assert cnf.nv < 160
    assert len(cnf.clauses) < 500
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        ok, _ = solver.propagate(assumptions=[*conflict, flag.id])
        assert not ok
        assert solver.solve(assumptions=[*conflict, -flag.id])
    assert model.solve(assumptions=[flag, *no_conflict]).status == "sat"
    assert model.solve(assumptions=[~flag, *no_conflict]).status == "unsat"


def test_regular_prunes_nonaccepting_sink():
    def compile_automaton(edges):
        model = Model()
        xs = model.int_vector("x", 8, 0, 1)
        flag = model.bool("accepted")
        model &= model.regular(xs, edges, 0, [0]).iff(flag)
        cnf = model.to_cnf()
        return cnf.nv, cnf.clauses

    edges = [(0, 0, 0)]
    dead_sink = [(0, 1, 1), (1, 0, 1), (1, 1, 1)]
    assert compile_automaton(edges + dead_sink) == compile_automaton(edges)

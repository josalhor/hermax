import itertools

import pytest
from pysat.solvers import Solver
from hermax.model import Model
from hermax.model.globals.cumulative import _order_indicator


@pytest.mark.parametrize(
    "domains",
    [
        ((0, 3), (0, 3)),
        ((-3, 1), (-3, 4)),
        ((-3, 4), (2, 5)),
        ((0, 1), (0, 7)),
        ((1, 4), (-2, 2)),
        ((0, 7), (0, 1)),
    ],
)
@pytest.mark.parametrize("offset", [-3, -1, 0, 1, 3])
def test_exact_order_indicator_and_complement(domains, offset):
    m = Model()
    m.set_integer_binary_threshold(2)
    a, b = [m.int(name, *domain) for name, domain in zip("ab", domains)]
    with m.physical_inspection():
        r = _order_indicator(m, a, b, offset)
        complement = _order_indicator(m, b, a, 1 - offset)
    if isinstance(r, bool):
        assert complement is not r
        for x, y in itertools.product(range(a.lb, a.ub + 1), range(b.lb, b.ub + 1)):
            assert r == (x + offset <= y)
        return
    assert m._lit_to_dimacs(r) == -m._lit_to_dimacs(complement)
    with m.physical_inspection():
        assert _order_indicator(m, a, b, offset) is r
    f = m.to_cnf()
    with Solver(name="g4", bootstrap_with=f.clauses) as solver:
        for x, y in itertools.product(range(a.lb, a.ub + 1), range(b.lb, b.ub + 1)):
            fixed = [
                m._lit_to_dimacs(lit)
                for v, val in ((a, x), (b, y))
                for lit in v._exact_value_atoms(val)
            ]
            expected = m._lit_to_dimacs(r if x + offset <= y else ~r)
            assert solver.solve(assumptions=fixed + [expected])
            assert not solver.solve(assumptions=fixed + [-expected])


def test_activity_load_reuses_boolean_across_resources():
    m = Model()
    m.set_integer_binary_threshold(2)
    a, b, c = [m.int(name, 0, 3) for name in "abc"]
    first = m.cumulative([a, b, c], [2, 3, 2], [1, 2, 1], 3, backend="task")
    second = m.cumulative([c, b, a], [2, 3, 2], [3, 4, 2], 7, backend="task")
    changed = m.cumulative([a, b, c], [2, 1, 2], [1, 2, 1], 3, backend="task")
    m.compile()
    x, y, z = [condition._posting_factory()._encoding._load(a)
               for condition in (first, second, changed)]

    def dims(load):
        return {m._lit_to_dimacs(t.literal) for t in load.terms}

    assert dims(x) == dims(y)
    assert len(dims(x) & dims(z)) == 1
    result = m.solve(assumptions=[a == 2, b == 0, c == 3])
    assert result.ok
    assert (result[x], result[y], result[z]) == (3, 6, 1)


@pytest.mark.parametrize("incremental", [False, True])
def test_shared_activity_survives_solve_and_independent_guards(incremental):
    m = Model()
    m.set_integer_binary_threshold(2)
    starts = [m.int("s" + str(i), 0, 3) for i in range(3)]
    gate = m.bool()
    m &= m.cumulative(starts, [2] * 3, [1] * 3, 2, backend="task").only_if(gate)
    simultaneous = [s == 0 for s in starts]
    assert m.solve(assumptions=[~gate, *simultaneous], incremental=incremental).ok
    assert not m.solve(assumptions=[gate, *simultaneous], incremental=incremental).ok
    previous = {
        key: lit
        for key, lit in m._definitions.canonical.items()
        if key[0] in ("integer_order_predicate", "circuit_and")
    }
    assert previous
    other = m.bool()
    m &= m.cumulative(starts, [2] * 3, [2] * 3, 4, backend="task").only_if(other)
    assert m.solve(assumptions=[~gate, ~other, *simultaneous], incremental=incremental).ok
    assert not m.solve(assumptions=[~gate, other, *simultaneous], incremental=incremental).ok
    assert all(m._definitions.lookup(key) is lit for key, lit in previous.items())
    assert {
        key
        for key in m._definitions.canonical
        if key[0] in ("integer_order_predicate", "circuit_and")
    } == set(previous)

"""Model IDs and solver relaxation IDs must be disjoint."""

import itertools

import pytest

from hermax.model import Model


@pytest.mark.parametrize("backend", ["coretrail", "rc2"])
@pytest.mark.parametrize("incremental", [False, True])
def test_soft_disjunction_does_not_capture_unused_assumption(backend, incremental):
    m = Model()
    a, b, unused = (m.bool(name) for name in ("a", "b", "unused"))
    m &= ~a
    m &= ~b
    with pytest.warns(FutureWarning):
        m.obj.add_soft(a | b, 5)
    assert m.to_wcnf().nv >= unused.id
    try:
        for value in (False, True):
            r = m.solve(
                incremental=incremental,
                maxsat_backend=backend,
                assumptions=[unused if value else ~unused],
            )
            assert r.status == "optimum" and r.cost == 5
            assert r[unused] is value
    finally:
        m.close_incremental()


@pytest.mark.parametrize("backend", ["coretrail", "rc2"])
def test_soft_relaxation_reserves_new_unused_variables_after_bind(backend):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= ~a
    m &= ~b
    try:
        assert m.solve(backend="maxsat", maxsat_backend=backend).ok
        z = m.bool("z")
        with pytest.warns(FutureWarning):
            m.obj.add_soft(a | b, 5)
        r = m.solve(assumptions=[~z])
        assert r.status == "optimum" and r.cost == 5
        # Allocating an objective after the soft clause must not charge
        # for the backend's relaxation variable in place of z.
        m.obj += 7 * z
        r = m.solve()
        assert r.status == "optimum" and r.cost == 5
        assert r[z] is False
        # Add hard constraints on that variable after the live solve.
        m &= ~z
        assert m.solve().status == "optimum"
        assert m.solve(assumptions=[z]).status == "unsat"
    finally:
        m.close_incremental()


def test_formula_headers_reserve_declared_unused_variables():
    m = Model()
    a = m.bool("a")
    m &= a
    z = m.bool("z")
    cnf, wcnf = m.to_cnf(), m.to_wcnf()
    assert cnf.nv == wcnf.nv == z.id
    assert list(map(tuple, cnf.clauses)) == [(a.id,)]
    assert list(map(tuple, wcnf.hard)) == [(a.id,)]


@pytest.mark.parametrize("backend", ["coretrail", "rc2"])
@pytest.mark.parametrize("violated", [False, True])
def test_new_counter_after_soft_disjunction_keeps_relaxation_private(backend, violated):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    xs = [m.bool(f"x{i}") for i in range(4)]
    m &= ~a if violated else a
    m &= ~b
    with pytest.warns(FutureWarning):
        m.obj.add_soft(a | b, 5)
    expected_cost = 5 if violated else 0
    try:
        assert m.solve(maxsat_backend=backend).cost == expected_cost
        m &= sum(xs) <= 2
        for values in itertools.product((False, True), repeat=4):
            r = m.solve(assumptions=[x if v else ~x for x, v in zip(xs, values)])
            if sum(values) <= 2:
                assert r.status == "optimum" and r.cost == expected_cost
                assert [r[x] for x in xs] == list(values)
            else:
                assert r.status == "unsat"
    finally:
        m.close_incremental()

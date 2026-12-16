"""Shared finite-domain facts must reduce encodings without losing models."""
from itertools import product

import pytest
from hermax.model import Model, sum_expr


def test_pending_weighted_permutation_compiles_to_constants():
    m = Model()
    x = m.int_vector("x", 10, 0, 9)
    coeffs = (223000, 25001, 2342, 12049, -698690, 101000,
              10610, 111, 1011032, -89790)
    expected = (4, 5, 2, 0, 3, 6, 8, 9, 1, 7)
    m &= x.all_different()
    m &= sum(c*v for c, v in zip(coeffs, x)) == 0
    m.compile()
    cnf = m.to_cnf()
    assert cnf.nv <= 1
    assert len(cnf.clauses) <= 2
    r = m.solve()
    assert r.ok and tuple(r[v] for v in x) == expected
    assert m.solve(assumptions=[x[0] == 3]).status == "unsat"
    assert m.solve(assumptions=[x[0] == 4]).ok


@pytest.mark.parametrize("conditional", [False, True])
def test_pending_distinct_is_not_a_global_fact_under_a_guard(conditional):
    m = Model()
    a, b = m.int("a", 0, 2), m.int("b", 0, 2)
    g = m.bool("g")
    constraint = m.vector([a, b]).all_different()
    m &= constraint.only_if(g) if conditional else constraint
    m &= a == 1
    m.compile()
    for i, j in product(range(3), repeat=2):
        for on in (False, True):
            r = m.solve(assumptions=[a == i, b == j, g if on else ~g])
            assert r.ok == (i == 1 and (i != j or (conditional and not on)))


@pytest.mark.parametrize("signed", [False, True])
def test_sparse_function_rewrite_preserves_every_supported_pair(signed):
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y = m.int("x", 1, 49), m.int("y", 1, 49)
    def square(v):
        return v.piecewise(base_value=1, steps={t: t*t for t in range(2, 50)})
    fx = (49**2 - sum_expr((2*t-1)*~(x >= t) for t in range(2, 50))
          if signed else square(x))
    m &= fx == square(y) + 192
    # Public predicate identities must survive the cofactor.
    probe = x >= 23
    m.compile()
    assert m._semantic.coverage["sparse_function_terms_removed"] > 0
    cnf = m.to_cnf()
    assert len(cnf.clauses) < 2000
    for a, b in product(range(1, 50), repeat=2):
        expected = a*a == b*b + 192
        r = m.solve(assumptions=[x == a, y == b])
        assert r.ok == expected, (a, b)
        if expected:
            assert r[x] == a and r[y] == b
            assert bool(r[probe]) == (a >= 23)
    m &= x >= 20
    r = m.solve()
    assert r.ok and r[x] >= 20 and r[x]**2 == r[y]**2 + 192


def test_correlated_piecewise_outputs_narrow_common_source():
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", 0, 6)
    y, z = (m.int(n, 0, 60) for n in ("y", "z"))
    fvals = (0, 2, 1, 4, 3, 6, 5)
    gvals = (5, 4, 3, 2, 1, 0, 6)
    f = x.piecewise(base_value=10*fvals[0], steps={i: 10*fvals[i] for i in range(1, 7)})
    g = x.piecewise(base_value=10*gvals[0], steps={i: 10*gvals[i] for i in range(1, 7)})
    m &= f == y
    m &= g == z
    m &= y+z == 60
    m.compile()
    facts = m._semantic.session.facts
    assert facts.domains[m._semantic.owners["int", id(x)]].small(10) == (1, 3, 5)
    cnf = m.to_cnf()
    assert cnf.nv <= 1485
    assert len(cnf.clauses) <= 4194
    for i in range(7):
        r = m.solve(assumptions=[x == i])
        assert r.ok == (fvals[i]+gvals[i] == 6)
        if r.ok:
            assert r[y] == 10*fvals[i] and r[z] == 10*gvals[i]

"""Posting-time unit simplification preserves observable flags and assumptions."""
from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.mark.parametrize("eager", [False, True])
def test_occupancy_pair_clauses_shorten_without_eliminating_flags(eager):
    m = Model()
    m.set_eager_compilation(eager)
    anchor = m.int("anchor", 0, 0)
    occupied = list(m.bool_vector("occupied", 4))
    pair = list(m.bool_vector("pair", 2))
    m &= ~(anchor == 0) | occupied[0]
    m &= ~occupied[3]
    m &= ~occupied[0] | ~occupied[1] | pair[0]
    m &= ~occupied[2] | ~occupied[3] | pair[1]
    m &= pair[0] + pair[1] <= 1
    cnf = m.to_cnf()
    clauses = {frozenset(row) for row in cnf.clauses}
    assert frozenset((occupied[0].id,)) in clauses
    assert frozenset((-occupied[1].id, pair[0].id)) in clauses
    assert frozenset((-occupied[2].id, -occupied[3].id, pair[1].id)) not in clauses
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in product((False, True), repeat=6):
            a, b, c, d, p, q = values
            expected = a and not d and (not b or p) and not (p and q)
            assumptions = [lit.id if v else -lit.id for lit, v in zip(occupied + pair, values)]
            assert solver.solve(assumptions=assumptions) == expected


def test_assumptions_and_soft_preferences_do_not_supply_units():
    m = Model()
    a, b, c = [m.bool(k) for k in "abc"]
    m.obj += a
    try:
        assert m.solve(assumptions=[~b]).ok
        m &= b | c
        assert m.solve(assumptions=[b, ~c, a]).ok
        assert m.solve(assumptions=[~b, c, a]).ok
        assert not m.solve(assumptions=[~b, ~c]).ok
    finally:
        m.close_incremental()


def test_enforced_units_survive_incremental_routing():
    m = Model()
    a, b, c = [m.bool(k) for k in "abc"]
    m &= a
    try:
        assert m.solve().ok
        m &= ~a | b
        m &= ~b | c
        assert not m.solve(assumptions=[~c]).ok
        assert m.solve(assumptions=[c]).ok
        m &= ~b
        assert not m.solve().ok
    finally:
        m.close_incremental()


def test_deferred_predicate_remains_defined_when_clause_is_satisfied():
    m = Model()
    m.set_strict_compilation(True)
    x = m.int("x", 0, 3)
    a = m.bool("a")
    predicate = x == 2
    m &= a
    m &= a | predicate
    m.compile()
    try:
        assert m.solve(assumptions=[x == 2, predicate]).ok
        assert not m.solve(assumptions=[x == 2, ~predicate]).ok
        assert not m.solve(assumptions=[x == 1, predicate]).ok
    finally:
        m.close_incremental()

"""The absolute value of an order integer has direct threshold predicates."""

import itertools

import pytest
from pysat.solvers import Solver
from hermax.model import Model


@pytest.mark.parametrize("lo,hi", [(-1, 1), (-5, 5), (-3, 7), (-8, 2), (-32, 32)])
@pytest.mark.parametrize("eager", [False, True])
def test_absolute_order_threshold_encoding(lo, hi, eager):
    m = Model()
    m.set_integer_binary_threshold(None)
    m.set_eager_compilation(eager)
    x = m.int("x", lo, hi)
    y = m.abs(x)
    if not eager:
        assert x._encoding_pending and y._encoding_pending
        assert m._top_id() == 0
    m.compile()
    m._lit_to_dimacs(y >= 1)
    cnf = m.to_cnf()
    width = max(-lo, hi)
    # Domain chains, then one OR equivalence or literal equivalence
    # per magnitude threshold. No extra sign or branch variables.
    assert cnf.nv == hi - lo + width
    assert len(cnf.clauses) == hi - lo - 1 + width - 1 + 3 * min(-lo, hi) + 2 * (
        width - min(-lo, hi)
    )
    xs, ys = list(x._threshold_ids()), list(y._threshold_ids())
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for xv, yv in itertools.product(range(lo, hi + 1), range(width + 1)):
            assumptions = [lit if xv >= k else -lit for k, lit in enumerate(xs, lo + 1)]
            assumptions += [lit if yv >= k else -lit for k, lit in enumerate(ys, 1)]
            assert solver.solve(assumptions=assumptions) == (yv == abs(xv))


@pytest.mark.parametrize("threshold", [None, 2, 8, 64])
@pytest.mark.parametrize("lo,hi", [(-5, 5), (-3, 7), (-8, 2)])
def test_absolute_lazy_and_incremental_encodings(threshold, lo, hi):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", lo, hi)
    flag = m.bool("flag")
    lazy = abs(x)
    before = m._top_id()
    assert x._encoding_pending
    assert m.solve().ok
    assert not x._encoding_pending
    assert m._top_id() >= before
    assert lazy._realized is None
    # Once the primary encoding exists, repeated solves must not allocate
    # an unobserved absolute value.
    before = m._top_id()
    assert m.solve().ok
    assert m._top_id() == before
    assert lazy._realized is None
    y = m.abs(x)
    m &= (lazy >= 2).iff(flag)
    try:
        for value in range(lo, hi + 1):
            result = m.solve(assumptions=[x == value])
            assert result.ok
            assert result[y] == abs(value)
            assert result[lazy] == abs(value)
            assert result[flag] == (abs(value) >= 2)
            opposite = ~flag if abs(value) >= 2 else flag
            assert m.solve(assumptions=[x == value, opposite]).status == "unsat"
    finally:
        m.close_incremental()


@pytest.mark.parametrize("value", [-8, -2, 0, 3, 8])
def test_absolute_order_channel_with_compacted_source(value):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -10, 10)
    y = m.abs(x)
    m &= x == value
    assert x._encoding_pending and y._encoding_pending
    result = m.solve()
    assert result.ok and result[y] == abs(value)
    assert not m.solve(assumptions=[y != abs(value)]).ok

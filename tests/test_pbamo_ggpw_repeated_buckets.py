"""Demand-driven watchdogs and arithmetic collapse of repeated bit buckets."""

import itertools

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


@pytest.mark.parametrize(
    "n,weight,bound,expected_clauses,expected_aux",
    [
        (50, 63, 1550, 1083, 333),
        (100, (1 << 32) - 1, (1 << 32) - 1, 990, 495),
    ],
)
def test_repeated_buckets_size_and_arithmetic(n, weight, bound, expected_clauses, expected_aux):
    lits = list(range(1, 2 * n + 1))
    weights = [weight, weight - 1] * n
    groups = [lits[i : i + 2] for i in range(0, len(lits), 2)]
    args = (list(zip(lits, weights)), groups, bound, len(lits), "ggpw", False)
    clauses, top = _pbamo.encode_leq(*args)
    packed, packed_top = _pbamo._encode_leq_packed(*args)
    assert list(map(tuple, packed)) == list(map(tuple, clauses))
    assert packed_top == top == len(lits) + expected_aux
    assert len(clauses) == expected_clauses
    amos = [[-a, -b] for a, b in groups]
    with Solver(bootstrap_with=clauses + amos) as solver:
        for count in (0, 1, n // 2 - 1, n // 2, n // 2 + 1, n):
            for offset in (0, 1):
                selected = {g[offset] for g in groups[:count]}
                expected = sum(weights[l - 1] for l in selected) <= bound
                assumptions = [l if l in selected else -l for l in lits]
                assert solver.solve(assumptions=assumptions) == expected
    # Fresh solver: no learned clauses contaminate the UP test.
    with Solver(bootstrap_with=clauses + amos) as solver:
        count = bound // weight
        selected = [g[0] for g in groups[:count]]
        ok, trail = solver.propagate(assumptions=selected)
        assert ok
        if bound - count * weight < weight - 1:
            assert {-l for g in groups[count:] for l in g} <= set(trail)


@pytest.mark.parametrize("width", [2, 4, 8, 31, 63, 64])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_repeated_buckets_signed_and_wide(width, emit_amo):
    mask = (1 << width) - 1
    lits = [-1, 2, -3, 4, -5, 6, 1]
    groups = [lits[:2], lits[2:4], lits[4:6], lits[6:]]
    weights = [mask, mask - 1, mask, mask - 1, mask, mask - 1, 1]
    bound = min(mask + 1, (1 << 63) - 1)
    args = (list(zip(lits, weights)), groups, bound, 10, "ggpw", emit_amo)
    clauses, top = _pbamo.encode_leq(*args)
    assert all(0 < abs(lit) <= top for row in clauses for lit in row)
    amos = [[-a, -b] for g in groups for a, b in itertools.combinations(g, 2)]
    with Solver(bootstrap_with=clauses if emit_amo else clauses + amos) as solver:
        for vals in itertools.product((False, True), repeat=6):

            def active(lit):
                return vals[abs(lit) - 1] == (lit > 0)

            expected = sum(w for l, w in zip(lits, weights) if active(l)) <= bound
            expected &= all(sum(active(l) for l in g) <= 1 for g in groups)
            assumptions = [i if v else -i for i, v in enumerate(vals, 1)]
            assert solver.solve(assumptions=assumptions) == expected

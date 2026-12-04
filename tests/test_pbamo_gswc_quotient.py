"""Reachability quotient, range transitions and bounded GSWC planning."""

from tests.isolated_runner import run_isolated
import itertools

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_gswc_quotient_small_bound(signed, emit_amo):
    lits = [-1, 2, -3, 4, -5, 6, 7, -8] if signed else list(range(1, 9))
    weights = [2] * 6 + [1, 1]
    groups = [lits[i : i + 2] for i in range(0, 8, 2)]
    args = (list(zip(lits, weights)), groups, 2, 12, "gswc", emit_amo)
    clauses, top = _pbamo.encode_leq(*args)
    packed, packed_top = _pbamo._encode_leq_packed(*args)
    assert list(map(tuple, packed)) == list(map(tuple, clauses))
    assert packed_top == top == 15
    assert len(clauses) == 14 + (4 if emit_amo else 0)
    amos = [[-a, -b] for a, b in groups]
    with Solver(bootstrap_with=clauses if emit_amo else clauses + amos) as solver:
        for vals in itertools.product((False, True), repeat=8):
            active = lambda lit: vals[abs(lit) - 1] == (lit > 0)
            expected = sum(w for l, w in zip(lits, weights) if active(l)) <= 2
            expected &= all(sum(active(l) for l in group) <= 1 for group in groups)
            ass = [i if v else -i for i, v in enumerate(vals, 1)]
            assert solver.solve(assumptions=ass) == expected
    with Solver(bootstrap_with=clauses if emit_amo else clauses + amos) as solver:
        # A weight-2 choice exhausts capacity: all choices in the other
        # groups must be falsified by unit propagation.
        for group in groups[:3]:
            for lit in group:
                ok, trail = solver.propagate(assumptions=[lit])
                assert ok
                assert {-l for g in groups for l in g if l != lit} <= set(trail)


@pytest.mark.parametrize("bound", [62, 63, 64])
def test_gswc_domain_representation_boundary(bound):
    weights = [1, 2, 7, 29, 61, 62, 63, 64, 65]
    lits = list(range(1, len(weights) + 1))
    groups = [lits[:3], lits[3:6], lits[6:]]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), groups, bound, len(lits), "gswc", True
    )
    with Solver(bootstrap_with=clauses) as solver:
        for vals in itertools.product((False, True), repeat=len(lits)):
            expected = sum(w for w, v in zip(weights, vals) if v) <= bound
            expected &= all(sum(vals[l - 1] for l in g) <= 1 for g in groups)
            ass = [i if v else -i for i, v in enumerate(vals, 1)]
            assert solver.solve(assumptions=ass) == expected


def test_gswc_dense_suffix_trim():
    n = 132
    k = n // 2
    clauses, top = _pbamo._encode_leq_packed(
        [(i, 1) for i in range(1, n + 1)], [[i] for i in range(1, n + 1)], k, n, "gswc", False
    )
    assert len(clauses) == 2 * k * (n - k)
    assert top == n + k * (n - k)
    with Solver(bootstrap_with=clauses) as solver:
        for count in (0, k - 1, k, k + 1, n):
            ass = [i if i <= count else -i for i in range(1, n + 1)]
            assert solver.solve(assumptions=ass) == (count <= k)


def test_gswc_large_clustered_range_planning():
    # The old planning budget falls back to a huge dense counter even
    # though the exact quotient has only linear-size transitions.
    run_isolated(_probe_gswc_large_clustered_range_planning, timeout=30)


def _probe_gswc_large_clustered_range_planning():
    from hermax.internal import _pbamo
    from pysat.solvers import Solver

    n = 1000
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        n = 10000
    except (ImportError, ValueError, OSError):
        pass
    w = list(range(100001, 100001 + n))
    weights = w * 3
    lits = list(range(1, 3 * n + 1))
    groups = [lits[i * n : (i + 1) * n] for i in range(3)]
    bound = 200000 + n
    clauses, top = _pbamo._encode_leq_packed(
        list(zip(lits, weights)), groups, bound, 3 * n, "gswc", False
    )
    assert len(clauses) == 8 * n - 4
    assert top == 5 * n - 1
    with Solver(bootstrap_with=clauses) as solver:
        choices = [(0, 0, 0), (1, 1, 0), (1, n - 1, 0), (1, n, 0), (n, n, 0), (1, 1, 1), (0, n, 0)]
        for row in choices:
            selected = {i * n + j for i, j in enumerate(row) if j}
            total = sum(weights[l - 1] for l in selected)
            assumptions = [l if l in selected else -l for l in lits]
            assert solver.solve(assumptions=assumptions) == (total <= bound)
        # Use a fresh solver for propagation (no learned clauses).
    with Solver(bootstrap_with=clauses) as solver:
        ok, trail = solver.propagate(assumptions=[1, n + 1])
        assert ok
        assert {-l for l in groups[2]} <= set(trail)

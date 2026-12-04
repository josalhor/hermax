"""Regression cases for avoidable PBAMO construction work."""

from tests.isolated_runner import run_isolated
import itertools

import pytest
from pysat.solvers import Solver


def test_mdd_sparse_capacity_intervals(pbamo_module):
    # All weights have a common large part plus distinct low bits.
    # The inequality is exactly at-most-20, despite its huge distinct sumset.
    run_isolated(_probe_mdd_sparse_capacity_intervals, timeout=15)


def _probe_mdd_sparse_capacity_intervals():
    from hermax.internal import _pbamo
    from pysat.solvers import Solver

    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    except (ImportError, ValueError, OSError):
        pass
    n = 40
    M = 2**n
    weights = [M + (1 << i) for i in range(n)]
    clauses, top = _pbamo.encode_leq(
        list(enumerate(weights, 1)), [[i] for i in range(1, n + 1)], 21 * M - 1, n, "mdd", False
    )
    assert top < 1000 and len(clauses) < 2000
    with Solver(bootstrap_with=clauses) as solver:
        assert solver.solve(assumptions=list(range(1, 21)))
        assert not solver.solve(assumptions=list(range(1, 22)))
        assert solver.solve(assumptions=list(range(21, 41)))
        assert not solver.solve(assumptions=list(range(20, 41)))


def test_mdd_sparse_capacity_iterative_stack(pbamo_module):
    from hermax.internal import _pbamo

    n = 550
    weights = [1000 + i % 2 for i in range(n)]
    clauses, top = _pbamo.encode_leq(
        list(enumerate(weights, 1)),
        [[i] for i in range(1, n + 1)],
        sum(weights) - 1,
        n,
        "mdd",
        False,
    )
    assert len(clauses) == n - 1
    assert top == 2 * n - 2
    with Solver(bootstrap_with=clauses) as solver:
        assert not solver.solve(assumptions=list(range(1, n + 1)))
        assert solver.solve(assumptions=list(range(1, n)) + [-n])


@pytest.mark.parametrize("encoder", ["gswc", "ggpw", "glpw"])
def test_grouped_capacity_redundant_large(pbamo_module, encoder):
    # Run in a separate process: a reverted GSWC implementation would
    # otherwise attempt to allocate hundreds of millions of variables.
    run_isolated(_probe_grouped_capacity_redundant_large, encoder, timeout=15)


def _probe_grouped_capacity_redundant_large(encoder):
    from hermax.internal import _pbamo

    n = 1000
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        n = 20000
    except (ImportError, ValueError, OSError):
        pass
    clauses, top = _pbamo.encode_leq(
        [(i, 1) for i in range(1, n + 1)], [[i] for i in range(1, n + 1)], n, n, encoder, False
    )
    assert clauses == [] and top == n


@pytest.mark.parametrize("encoder", ["gswc", "ggpw"])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_capacity_redundant_after_overweight_terms(pbamo_module, encoder, emit_amo):
    from hermax.internal import _pbamo

    # After x1 is forced false, every assignment respecting AMO fits.
    terms = [(1, 100), (2, 2), (3, 5), (4, 3)]
    groups = [[1, 2], [3, 4]]
    clauses, top = _pbamo.encode_leq(terms, groups, 7, 4, encoder, emit_amo)
    assert top == 4
    assert clauses == ([[-1, -2], [-3, -4], [-1]] if emit_amo else [[-1]])


@pytest.mark.parametrize("encoder", ["gswc", "ggpw"])
def test_large_redundant_bound(pbamo_module, encoder):
    from hermax.internal import _pbamo

    # The GGPW comparator must not narrow a 64-bit threshold on wasm32.
    clauses, top = _pbamo.encode_leq([(1, 1)], [[1]], 1 << 32, 1, encoder, False)
    assert clauses == [] and top == 1


@pytest.mark.parametrize(
    "weights,bound",
    [
        ([(1 << 64) - 2, (1 << 64) - 3, 1], (1 << 64) - 1),
        ([(1 << 64) - 2, (1 << 64) - 3, (1 << 64) - 4], (1 << 64) - 1),
        ([(1 << 63), (1 << 63) - 1, 1, 2], (1 << 64) - 1),
        ([(1 << 64) - 1, (1 << 64) - 2, (1 << 64) - 3, (1 << 64) - 4], (1 << 64) - 1),
    ],
)
def test_glpw_excluded_capacity_overflow(pbamo_module, weights, bound):
    from hermax.internal import _pbamo

    terms = list(enumerate(weights, 1))
    groups = [[i] for i, _ in terms]
    clauses, _ = _pbamo.encode_leq(terms, groups, bound, len(weights), "glpw", False)
    with Solver(bootstrap_with=clauses) as solver:
        for values in itertools.product([False, True], repeat=len(weights)):
            assumptions = [i if v else -i for i, v in enumerate(values, 1)]
            assert solver.solve(assumptions=assumptions) == (
                sum(w for w, v in zip(weights, values) if v) <= bound
            )


def test_mdd_mixed_interval_arithmetic(pbamo_module):
    import random
    from hermax.internal import _pbamo

    rng = random.Random(21723)
    for _ in range(80):
        n = 7
        lits = [i if rng.randrange(2) else -i for i in range(1, n + 1)]
        rng.shuffle(lits)
        groups = [lits[:3], lits[3:5], lits[5:]]
        weights = [rng.choice([1, 2, 3, 10**8, 10**8 + 1, 10**8 + 7]) for _ in lits]
        bound = rng.randrange(sum(weights) + 1)
        terms = list(zip(lits, weights))
        clauses, _ = _pbamo.encode_leq(terms, groups, bound, n, "mdd", True)
        with Solver(bootstrap_with=clauses) as solver:
            for values in itertools.product([False, True], repeat=n):

                def active(lit):
                    return values[abs(lit) - 1] == (lit > 0)

                expected = sum(w for lit, w in terms if active(lit)) <= bound
                expected &= all(sum(active(lit) for lit in group) <= 1 for group in groups)
                assumptions = [i if v else -i for i, v in enumerate(values, 1)]
                assert solver.solve(assumptions=assumptions) == expected

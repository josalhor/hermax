"""Regression coverage for demand-driven structured PB construction."""

from tests.isolated_runner import run_isolated
import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.encoder import pbamo
from hermax.encoder._packed import PBAMOEnc as PackedPBAMOEnc
from hermax.internal import _pbamo


def _check_arithmetic(clauses, lits, weights, groups, bound, equality=False):
    n = max(map(abs, lits))
    with Solver(bootstrap_with=clauses) as solver:
        for values in itertools.product((False, True), repeat=n):
            active = lambda lit: values[abs(lit) - 1] == (lit > 0)
            total = sum(w for lit, w in zip(lits, weights) if active(lit))
            expected = total == bound if equality else total <= bound
            expected &= all(sum(active(lit) for lit in group) <= 1 for group in groups)
            assumptions = [i if v else -i for i, v in enumerate(values, 1)]
            assert solver.solve(assumptions=assumptions) == expected


@pytest.mark.parametrize("encoder", ["ggpw", "gswc"])
def test_demand_driven_counter_arithmetic(encoder):
    rng = random.Random(938712)
    for _ in range(80):
        n = 7
        lits = [i * rng.choice((-1, 1)) for i in range(1, n + 1)]
        rng.shuffle(lits)
        groups = [lits[:2], lits[2:4], lits[4:6], lits[6:]]
        weights = [rng.randrange(65, 200) for _ in lits]
        bound = rng.randrange(70, 650)
        clauses, _ = _pbamo.encode_leq(list(zip(lits, weights)), groups, bound, n, encoder, True)
        _check_arithmetic(clauses, lits, weights, groups, bound)


@pytest.mark.parametrize(
    "weights,bound",
    [
        ([1] * 2000, 1),
        ([3, 4] * 1000, 5),
    ],
)
def test_ggpw_truncated_carries_and_merges(weights, bound):
    n = len(weights)
    lits = list(range(1, n + 1))
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), [[i] for i in lits], bound, n, "ggpw", False
    )
    assert len(clauses) < 20 * n
    assert top < 12 * n
    with Solver(bootstrap_with=clauses) as solver:
        assert solver.solve(assumptions=[1])
        assert not solver.solve(assumptions=[1, 2])


def test_gswc_sparse_large_counter():
    clauses, top = _pbamo.encode_leq(
        [(1, 100000), (2, 100001)], [[1], [2]], 100001, 2, "gswc", False
    )
    assert clauses == [[-1, -2]]
    assert top == 2
    _check_arithmetic(clauses, [1, 2], [100000, 100001], [[1], [2]], 100001)


def test_glpw_compact_virtual_ranges():
    # The old implementation eagerly allocated quadratic virtual-node
    # storage even though it emitted only O(n log n) clauses in this case.
    run_isolated(_probe_glpw_compact_virtual_ranges, timeout=20)


def _probe_glpw_compact_virtual_ranges():
    from hermax.internal import _pbamo
    from pysat.solvers import Solver

    n = 1000
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
        n = 3000
    except (ImportError, ValueError, OSError):
        pass
    lits = list(range(1, n + 1))
    clauses, top = _pbamo.encode_leq(
        [(i, 1) for i in lits], [[i] for i in lits], n - 1, n, "glpw", False
    )
    assert len(clauses) < 20 * n and top < 20 * n
    with Solver(bootstrap_with=clauses) as solver:
        assert not solver.solve(assumptions=lits)
        assert solver.solve(assumptions=lits[:-1] + [-n])


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_rggt_equal_step_sumsets_and_capacity(delta):
    n = 1000
    lits = list(range(1, 3 * n + 1))
    weights = list(range(1, n + 1)) * 3
    groups = [lits[i * n : (i + 1) * n] for i in range(3)]
    clauses, top = _pbamo.encode_eq(
        list(zip(lits, weights)), groups, 3 * n + delta, 3 * n, "rggt", False
    )
    if delta == 1:
        assert list(map(list, clauses)) == [[]]
        assert top == 3 * n
    elif delta == 0:
        assert len(clauses) == 3 * n
        assert top == 3 * n
    else:
        assert len(clauses) == 3 * n + 3
        assert top == 3 * n + 1
    with Solver(bootstrap_with=clauses) as solver:
        for selected in ([n, 2 * n, 3 * n], [n - 1, 2 * n, 3 * n], [n - 2, 2 * n, 3 * n]):
            ass = [lit if lit in selected else -lit for lit in lits]
            assert solver.solve(assumptions=ass) == (
                sum(weights[l - 1] for l in selected) == 3 * n + delta
            )


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
@pytest.mark.parametrize("nested_eo", [False, True])
def test_nested_candidates_reuse_maximal_amo(backend, nested_eo):
    n = 100
    lits = list(range(1, n + 1))
    candidates = (
        {"amo_groups": [lits], "eo_groups": [lits[:50]]}
        if nested_eo
        else {"amo_groups": [lits, lits[:50]]}
    )
    cnf = backend.auto_leq(lits=lits, weights=[2] * n, bound=2, **candidates)
    assert cnf.nv == 2 * n - 1
    assert len(cnf.clauses) == 3 * n - 3 + int(nested_eo)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for selected in [[], [1], [51], [1, 2], [1, 51]]:
            ass = [lit if lit in selected else -lit for lit in lits]
            expected = len(selected) <= 1 and (not nested_eo or sum(l <= 50 for l in selected) == 1)
            assert solver.solve(assumptions=ass) == expected


def test_nested_complementary_eo_does_not_add_tautology():
    cnf = pbamo.PBAMOEnc.auto_leq(
        lits=[-2, 1, -1],
        weights=[8, 9, 1],
        bound=5,
        amo_groups=[[-2], [1, -1]],
        eo_groups=[[-2], [-1, 1]],
    )
    assert not any(any(-lit in clause for lit in clause) for clause in cnf.clauses)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        assert not solver.solve()

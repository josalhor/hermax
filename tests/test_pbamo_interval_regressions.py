"""Regression coverage for interval sweeps and factored MDD pruning."""

from tests.isolated_runner import run_isolated
import hashlib

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


def rggt_case(n, delta):
    lits = list(range(1, 4 * n + 1))
    groups = [lits[i * n : (i + 1) * n] for i in range(4)]
    weights = list(range(1, n + 1)) * 4
    return list(zip(lits, weights)), groups, 4 * n - delta, len(lits)


def mdd_case(n):
    low = n * 100
    lits = list(range(1, low + 2 * n + 3))
    weights = (
        [4 * low + i for i in range(1, n + 1)]
        + [2 * low + i for i in range(1, n + 2)]
        + [1] * low
        + [2 * low + n]
    )
    groups = [lits[:n], lits[n:-1], lits[-1:]]
    return list(zip(lits, weights)), groups, 6 * low + n, len(lits)


@pytest.mark.parametrize(
    "enc,n,delta,count,top,digest",
    [
        (
            "rggt",
            100,
            3,
            19,
            407,
            "f856d721fed9a42db25fc6de368e5f82fd4cdb85a8207e047b97b51023e3859d",
        ),
        (
            "rggt",
            100,
            5,
            46,
            411,
            "2455d103e4489af57da6f8386e0a7d060f27c4832aaa2776428ec66cc8ce87f0",
        ),
        (
            "rggt",
            100,
            16,
            409,
            433,
            "05725ff44645904b14fbf8189091df50a5c37db110d78bd56f5eb39b861650a7",
        ),
        (
            "rggt",
            100,
            30,
            1396,
            461,
            "36c81e848a44c1c44b4fe75570cf24663f526500e715b2e2baa15f0b56ee1b47",
        ),
        (
            "rggt",
            300,
            3,
            19,
            1207,
            "cc5352b85d919ba32ab6355e009ded96f9ed417a9fcd14d9b51ff9bbf6299b63",
        ),
        (
            "rggt",
            300,
            5,
            46,
            1211,
            "a7da7747a8482a2ee7851be65807ab55ca61dfce4baff7cef6fb2be1b7c8f182",
        ),
        (
            "rggt",
            300,
            16,
            409,
            1233,
            "55124d7478159f6491ae1449edaf2d4acb1f390155f37b55d6723193ab4a34a1",
        ),
        (
            "rggt",
            300,
            30,
            1396,
            1261,
            "427497c674f177cbc221077e6b15e7676c5f49eab507acc719cd2f26e5091f5b",
        ),
        (
            "mdd",
            10,
            0,
            31,
            1032,
            "1ce041e1a0de7bc4bd6a143cb41fc190773c19e0d25262c60562690b90ace8b1",
        ),
        (
            "mdd",
            100,
            0,
            301,
            10302,
            "207b75476d5bf470214a7aa5d7de64bd580980b870be954ccfcfafb89d4c4428",
        ),
    ],
)
def test_interval_construction_snapshot(enc, n, delta, count, top, digest):
    args = rggt_case(n, delta) if enc == "rggt" else mdd_case(n)
    clauses, nv = _pbamo.encode_leq(*args, enc, False)
    result = hashlib.sha256()
    for clause in clauses:
        result.update((str(tuple(clause)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


def test_rggt_multiple_boundaries_large_progressions():
    n = 10000
    clauses, top = _pbamo.encode_leq(*rggt_case(n, 5), "rggt", False)
    assert (len(clauses), top) == (46, 4 * n + 11)
    with Solver(bootstrap_with=clauses) as solver:
        for delta in (0, 4, 5, 6):
            selected = {n - delta, 2 * n, 3 * n, 4 * n}
            assumptions = [lit if lit in selected else -lit for lit in range(1, 4 * n + 1)]
            assert solver.solve(assumptions=assumptions) == (delta >= 5)


def test_mdd_large_nonterminal_irrelevant_tail():
    run_isolated(_probe_mdd_large_nonterminal_irrelevant_tail, timeout=30)


def _probe_mdd_large_nonterminal_irrelevant_tail():
    from hermax.internal import _pbamo
    from pysat.solvers import Solver

    n = 300
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        n = 1000
    except (ImportError, ValueError, OSError):
        pass
    low = n * 100
    lits = list(range(1, low + 2 * n + 3))
    weights = (
        [4 * low + i for i in range(1, n + 1)]
        + [2 * low + i for i in range(1, n + 2)]
        + [1] * low
        + [2 * low + n]
    )
    groups = [lits[:n], lits[n:-1], lits[-1:]]
    bound = 6 * low + n
    clauses, top = _pbamo._encode_leq_packed(
        list(zip(lits, weights)), groups, bound, len(lits), "mdd", False
    )
    assert len(clauses) == 3 * n + 1
    assert top == len(lits) + n
    with Solver(bootstrap_with=clauses) as solver:
        for selected in ([1, n + 1], [n, 2 * n], [n, 2 * n + 2], [1, 2 * n + 2, lits[-1]]):
            assumptions = [lit if lit in selected else -lit for lit in lits]
            assert solver.solve(assumptions=assumptions) == (
                sum(weights[l - 1] for l in selected) <= bound
            )

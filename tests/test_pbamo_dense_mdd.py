"""Pin the factored MDD encoding across dense and sparse-prefix caches."""

import hashlib

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


@pytest.mark.parametrize(
    "n,kind,count,top,digest",
    [
        (
            33,
            "dense",
            2880,
            844,
            "712492c50b78b571939b487cada82278429cea08b64199880bc663c8e800e1cd",
        ),
        (
            33,
            "sparse_prefix",
            6737,
            1844,
            "85c942dd783477e4d2897acbb0ee9582e2defb6a48436c6c13be28bf508159db",
        ),
        (
            100,
            "dense",
            29799,
            7799,
            "7864da2aedd53122f85648976913e0ec145f8a6d17dc625df8ab8a7b32dfc4e2",
        ),
        (
            100,
            "sparse_prefix",
            67237,
            17304,
            "501c407d4932ba8d3c80a1ec6ad809a71d15b910abc6f2c91e46df420eb4ec27",
        ),
        (
            550,
            "dense",
            906399,
            228524,
            "69a4a92b50c956c6b0f90a2d75da3b09afd088025a4732bbd58f7394920b6025",
        ),
    ],
)
def test_dense_mdd_snapshots(n, kind, count, top, digest):
    lits = list(range(1, 3 * n + 1))
    groups = [lits[3 * i : 3 * i + 3] for i in range(n)]
    weights = [1, 2, 3] * n if kind == "dense" else [3, 5, 7] * (n - 1) + [1, 2, 3]
    bound = max(64, sum(max(weights[3 * i : 3 * i + 3]) for i in range(n)) // 2)
    clauses, nv = _pbamo._encode_leq_packed(
        list(zip(lits, weights)), groups, bound, len(lits), "mdd", False
    )
    result = hashlib.sha256()
    for clause in clauses:
        result.update((str(tuple(clause)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


def test_dense_mdd_weighted_groups_at_boundary():
    n = 550
    lits = list(range(1, 3 * n + 1))
    groups = [lits[3 * i : 3 * i + 3] for i in range(n)]
    weights = [1, 2, 3] * n
    bound = 3 * n // 2
    clauses, _ = _pbamo._encode_leq_packed(
        list(zip(lits, weights)), groups, bound, len(lits), "mdd", False
    )
    chosen = set(lits[2 : 3 * (n // 2) : 3])
    with Solver(bootstrap_with=clauses) as solver:
        for selected, expected in ((chosen, True), (chosen | {3 * (n // 2) + 1}, False)):
            assert solver.solve(assumptions=[l if l in selected else -l for l in lits]) == expected

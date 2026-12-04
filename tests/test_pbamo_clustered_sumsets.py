"""Dense positive tails must preserve the minRatio tree and emitted CNF."""

import hashlib

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


def clustered_case(n, offset, mixed=False):
    lits = list(range(1, 3 * n + 1))
    groups = [lits[i * n : (i + 1) * n] for i in range(3)]
    weights = list(range(offset, offset + n)) * 3
    if mixed:
        weights[n : 2 * n] = [offset + 3 * i for i in range(n)]
    bound = sum(max(weights[i * n : (i + 1) * n]) for i in range(3)) - 2
    return list(zip(lits, weights)), groups, bound, len(lits)


@pytest.mark.parametrize("offset", [100, 1000000])
@pytest.mark.parametrize(
    "n,mixed,count,top,digest",
    [
        (10, False, 7, 33, "0c1168703daa3ee830982d8ef09529f0e9e26f14ee613a4b72b166354eb5f8cb"),
        (10, True, 5, 32, "a264481e654daf3d0597f584d870287de80fc00a0dc6cf956331cace2be21c8a"),
        (100, False, 7, 303, "16eb3db719827fcce251423bbc2b63b6f940adcedb00a7ff50817082f4fc192f"),
        (100, True, 5, 302, "dfa94bf1edb2769dcc1d365edccb8b45756d95f6955b73c2c052edae59b3f945"),
        (300, False, 7, 903, "e019c20b2ebc1df07bbd052bd4a9115fd78906eadf1d12c28f1d31b780a4cc38"),
        (300, True, 5, 902, "6ba42640ab89eec64a5ba9edda87a739515e168c93f5bd5c05b024de7ce7213f"),
    ],
)
def test_clustered_sumset_snapshot(offset, n, mixed, count, top, digest):
    args = clustered_case(n, offset, mixed)
    clauses, nv = _pbamo.encode_leq(*args, "rggt", False)
    result = hashlib.sha256()
    for clause in clauses:
        result.update((str(tuple(clause)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


@pytest.mark.parametrize("mixed", [False, True])
def test_large_clustered_sumsets(mixed):
    n = 10000
    terms, groups, bound, top = clustered_case(n, 1000000, mixed)
    clauses, nv = _pbamo._encode_leq_packed(terms, groups, bound, top, "rggt", False)
    assert (len(clauses), nv - top) == ((5, 2) if mixed else (7, 3))
    weights = dict(terms)
    with Solver(bootstrap_with=clauses) as solver:
        for selected in (
            [n, 2 * n, 3 * n],
            [n - 1, 2 * n, 3 * n],
            [n - 2, 2 * n, 3 * n],
            [n, 2 * n - 1, 3 * n],
        ):
            chosen = set(selected)
            assumptions = [lit if lit in chosen else -lit for lit, _ in terms]
            assert solver.solve(assumptions=assumptions) == (
                sum(weights[l] for l in chosen) <= bound
            )

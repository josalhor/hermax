"""Pin circuit order across support filtering, lifetime and MDD reductions."""

import hashlib

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


@pytest.mark.parametrize(
    "kind,n,count,top,digest",
    [
        (
            "support",
            100,
            318,
            305,
            "51bf11f0cb5bc8fdf5bb947a833a089f8f1323ade6decd0a00e49fb058d00b20",
        ),
        ("jump", 100, 996, 400, "beca9d5c5dc28eaafe8ecf03a3a0577ebdb02bc83958e096a455e65190858038"),
        (
            "support",
            500,
            1518,
            1505,
            "776a90a12932bc31451cdcc77e724f90127315966bcf28ab32a334da828507d0",
        ),
        (
            "jump",
            500,
            4996,
            2000,
            "3f693e2bf1e8a158684321024d959ed2ad462bcf9d43c42179ecf1172f13b128",
        ),
        ("gmto", 17, 584, 195, "99fcee291abaee342cc6284b99aeeb5f3e5ee579453adf15cf3b3566cc002b79"),
        (
            "gmto",
            65,
            7072,
            1027,
            "01225be88a54ad45f6effe6af83b4ee5a278fdcc2e2531eddad84ed9a19e6783",
        ),
        (
            "gmto",
            513,
            433549,
            10754,
            "cc90e47df04f632c916a9a1b8e984f9abf4fb49f6cb945b327fa82a30a0b124e",
        ),
        ("mdd", 40, 979, 529, "11bad512e6296fa53c927a2987461a55edf5fa847379554167d23db176474fed"),
        (
            "mdd",
            550,
            19861,
            10225,
            "6c1d8927b47b7ff1e3a16877a1803d042e11887b016ebf5c7c4900765010f8a8",
        ),
    ],
)
def test_exact_support_and_lifetime_snapshots(kind, n, count, top, digest):
    if kind == "support":
        lits = list(range(1, 3 * n + 1))
        groups = [lits[:n], lits[n : 2 * n], lits[2 * n :]]
        weights = list(range(1, n + 1)) * 3
        bound = 3 * n - 2
    elif kind == "jump":
        lits = list(range(1, 2 * n + 2))
        groups = [lits[:n], lits[n : 2 * n], lits[2 * n :]]
        weights = list(range(1, n + 1)) * 2 + [1]
        bound = n + 1
    else:
        lits = list(range(1, n + 1))
        groups = [[lit] for lit in lits]
        if kind == "gmto":
            weights = [257] * (n - 1) + [256]
            bound = 257
        else:
            weights = [3 if i % 7 == 0 else 1 for i in lits]
            bound = 20

    args = (list(zip(lits, weights)), groups, bound, len(lits))
    if kind in ("support", "jump"):
        clauses, nv = _pbamo.encode_eq(*args, "rggt", False)
    else:
        clauses, nv = _pbamo.encode_leq(*args, kind, False)

    result = hashlib.sha256()
    for row in clauses:
        result.update((str(tuple(row)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


@pytest.mark.parametrize("kind", ["support", "jump"])
def test_large_sparse_parent_equality(kind):
    n = 5000
    if kind == "support":
        lits = list(range(1, 3 * n + 1))
        groups = [lits[:n], lits[n : 2 * n], lits[2 * n :]]
        weights = list(range(1, n + 1)) * 3
        bound = 3 * n - 2
        cases = [(n - 2, 2 * n, 3 * n), (n - 1, 2 * n, 3 * n), (n - 1, 2 * n - 1, 3 * n)]
        count = 3 * n + 18
    else:
        lits = list(range(1, 2 * n + 2))
        groups = [lits[:n], lits[n : 2 * n], lits[2 * n :]]
        weights = list(range(1, n + 1)) * 2 + [1]
        bound = n + 1
        cases = [(1, 2 * n), (1, 2 * n, 2 * n + 1), (1, 2 * n - 1, 2 * n + 1)]
        count = 10 * n - 4
    clauses, _ = _pbamo.encode_eq(list(zip(lits, weights)), groups, bound, len(lits), "rggt", False)
    assert len(clauses) == count
    with Solver(bootstrap_with=clauses) as solver:
        for selected in cases:
            # Complete assignments respect the externally supplied AMOs.
            assumptions = [lit if lit in selected else -lit for lit in lits]
            assert solver.solve(assumptions=assumptions) == (
                sum(weights[l - 1] for l in selected) == bound
            )

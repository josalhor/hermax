"""Pin deterministic construction and the improved MDD encoding size."""

from tests.isolated_runner import run_isolated
import hashlib

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


@pytest.mark.parametrize(
    "encoder,n,bound,count,top,digest",
    [
        ("rggt", 21, 20, 3, 23, "582e5ddeaa9b167575eb3b57e070ac79c83df7ae3e8f750c5a6a06dffa4a0522"),
        (
            "rggt",
            21,
            15,
            43,
            28,
            "5a574261a10af1742678d665f9e3d17cc71badd0bfe170ab1271691f049c8e6d",
        ),
        ("rggt", 63, 62, 3, 65, "7338930a23dd0e6259c1146ba6caae359106752835bcbec80d7bcd2c5e6dffee"),
        (
            "rggt",
            63,
            43,
            421,
            84,
            "281d8ff4bf862ec875142682c57c05deeaa754883fba20d1a23fdc0aeb747c57",
        ),
        (
            "rggt",
            31,
            69,
            158,
            42,
            "403e9fd37c9c5811f908c593b1e1f819439c64c6700fc569f94e9d83a0d566c9",
        ),
        (
            "rggt",
            31,
            70,
            201,
            45,
            "9019bc16a7f20fd4a57319f78720c2d6a08fc84b494ac676ef37b2a3036d989a",
        ),
        (
            "rggt",
            31,
            71,
            187,
            43,
            "06e75f1c3bcde955c004ea580e54fa16a26b6f4994f6b1f1f7b5bc8ce0c59319",
        ),
        (
            "rggt",
            31,
            139,
            133,
            43,
            "39c253ebacbaa45477cd5d0975591bfbcc024ad9fe72fd8bf9a48c15bc423d5e",
        ),
        (
            "gswc",
            20,
            10,
            199,
            119,
            "6bda93f1c29f6f1f31532511d7628604c9acf5ec350cd11ffea39580d8042526",
        ),
        (
            "gswc",
            100,
            50,
            4999,
            2599,
            "4e81b750a057cef085c65761ec0358d8408846813419b92acc6b14d0bc1a95a8",
        ),
        ("mdd", 16, 53, 7, 18, "93d59bfa97e53405b57a449aaf743e3defa5e926812b034dc89008c3f30e2eea"),
        (
            "mdd",
            106,
            53,
            7,
            108,
            "48c5408c27dc017397555833142054de3f52cc9ad8d027c7ceb145a13bde963f",
        ),
    ],
)
def test_exact_construction_snapshots(encoder, n, bound, count, top, digest):
    lits = list(range(1, n + 1))
    if encoder == "rggt" and n == 31:
        groups = [lits[:10], lits[10:20], lits[20:30], lits[30:]]
        weights = [7 * i for i in range(1, 11)] * 3 + [1]
    elif encoder == "rggt":
        size = n // 3
        groups = [lits[:size], lits[size : 2 * size], lits[2 * size :]]
        weights = list(range(1, size + 1)) * 3
    elif encoder == "gswc":
        groups = [[lit] for lit in lits]
        weights = [1] * n
    else:
        groups = [lits[:3], lits[3:]]
        weights = [31, 32, 33, 21, 22, 23] + [1] * (n - 6)
    clauses, nv = _pbamo.encode_leq(list(zip(lits, weights)), groups, bound, n, encoder, False)
    result = hashlib.sha256()
    for row in clauses:
        result.update((str(tuple(row)) + "\n").encode())
    assert (len(clauses), nv, result.hexdigest()) == (count, top, digest)


def test_mdd_large_irrelevant_tail():
    # Keep the large allocation test in a child process. The previous
    # implementation reserved an arc per low-weight literal at each node.
    run_isolated(_probe_mdd_large_irrelevant_tail, timeout=30)


def _probe_mdd_large_irrelevant_tail():
    from hermax.internal import _pbamo
    from pysat.solvers import Solver

    low, high = 10000, 300
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        low, high = 100000, 1000
    except (ImportError, ValueError, OSError):
        pass
    lits = list(range(1, low + 2 * high + 1))
    weights = (
        [3 * low + i for i in range(1, high + 1)]
        + [2 * low + i for i in range(1, high + 1)]
        + [1] * low
    )
    groups = [lits[:high], lits[high:]]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), groups, 5 * low + high, len(lits), "mdd", False
    )
    assert len(clauses) == 3 * high - 2
    assert top == len(lits) + high - 1
    with Solver(bootstrap_with=clauses) as solver:
        assert solver.solve(assumptions=[1, high + 1])
        assert not solver.solve(assumptions=[high, 2 * high])
        assert solver.solve(assumptions=[high, 2 * high + 1])


def test_rggt_large_progressions_with_internal_two_interval_parent():
    n = 10000
    lits = list(range(1, 3 * n + 1))
    groups = [lits[:n], lits[n : 2 * n], lits[2 * n :]]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, list(range(1, n + 1)) * 3)), groups, 3 * n - 1, len(lits), "rggt", False
    )
    assert len(clauses) == 3
    assert top == len(lits) + 2
    with Solver(bootstrap_with=clauses) as solver:
        assert not solver.solve(assumptions=[n, 2 * n, 3 * n])
        assert solver.solve(assumptions=[n - 1, 2 * n, 3 * n])

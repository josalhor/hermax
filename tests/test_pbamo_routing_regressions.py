"""PBAMO routing, nested cliques, and shared native circuit regressions."""

import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.encoder import pbamo
from hermax.encoder._packed import PBAMOEnc as PackedPBAMOEnc


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
@pytest.mark.parametrize("operation", ["auto_leq", "auto_eq"])
@pytest.mark.parametrize("bound", [0, 1, 2, -1])
def test_empty_eo_is_impossible(backend, operation, bound):
    cnf = getattr(backend, operation)(
        lits=[1, 2], weights=[1, 1], bound=bound, eo_groups=[[]], top_id=1
    )
    assert list(map(list, cnf.clauses)) == [[]]
    assert cnf.nv == 2


@pytest.mark.parametrize("operation", ["auto_leq", "auto_eq"])
@pytest.mark.parametrize("bad", [True, 1.0, 1.9, "1", 0])
@pytest.mark.parametrize("group_kw", ["amo_groups", "eo_groups", "groups"])
def test_candidate_and_partition_types_not_coerced(operation, bad, group_kw):
    with pytest.raises(ValueError, match="non-zero integers"):
        getattr(pbamo.PBAMOEnc, operation)(
            lits=[1, 2], weights=[1, 1], bound=1, **{group_kw: [[bad], [2]]}
        )


@pytest.mark.parametrize("operation", ["auto_leq", "auto_eq"])
def test_negative_structured_bound(operation):
    lits = list(range(1, 21))
    cnf = getattr(pbamo.PBAMOEnc, operation)(
        lits=lits, weights=[1] * 20, bound=-1, amo_groups=[lits]
    )
    assert list(map(list, cnf.clauses)) == [[]]


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
@pytest.mark.parametrize("weight", [1, 2000, 1 << 64])
def test_redundant_partition_skips_pb_backend(monkeypatch, backend, weight):
    def reject(*args, **kwargs):
        raise AssertionError("a redundant PB was routed to an encoder")

    monkeypatch.setattr(pbamo, "_choose_portfolio_prepared", reject)
    monkeypatch.setattr(pbamo, "choose_cardinality_portfolio", reject)
    lits = list(range(1, 201))
    cnf = backend.auto_leq(
        lits=lits,
        weights=[weight] * 200,
        bound=2 * weight,
        groups=[lits[:100], lits[100:]],
        top_id=100,
    )
    assert list(cnf.clauses) == []
    assert cnf.nv == 200


@pytest.mark.parametrize("operation", ["auto_leq", "auto_eq"])
@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
@pytest.mark.parametrize(
    "weights,bound",
    [
        ([1 << 63, 1 << 63], 1 << 63),
        ([(1 << 63) - 1, (1 << 63) - 2], (1 << 63) - 1),
        ([(1 << 63) + 1, (1 << 63) - 1], 1 << 63),
        ([1 << 80, 1 << 80], 1 << 80),
        ([1 << 63, 1 << 63], (1 << 63) + 1),
    ],
)
@pytest.mark.parametrize("eo", [None, [[1]]])
def test_automatic_wide_pb_matches_arithmetic(operation, backend, weights, bound, eo):
    cnf = getattr(backend, operation)(lits=[1, 2], weights=weights, bound=bound, eo_groups=eo)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product((False, True), repeat=2):
            total = sum(w for w, v in zip(weights, values) if v)
            expected = total <= bound if operation == "auto_leq" else total == bound
            expected &= eo is None or values[0]
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
def test_redundant_pb_preserves_candidates(backend):
    cnf = backend.auto_leq(
        lits=[1, 2, 3, 4], weights=[2000] * 4, bound=4000, amo_groups=[[1, 2]], eo_groups=[[3, 4]]
    )
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product((False, True), repeat=4):
            expected = sum(values[:2]) <= 1 and sum(values[2:]) == 1
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


@pytest.mark.parametrize(
    "policy",
    [pbamo.OverlapPolicy.baseline_paper, pbamo.OverlapPolicy.paper_best_fit_dynamic_future],
)
def test_nested_candidates_preserve_order_without_expanding_pairs(monkeypatch, policy):
    rng = random.Random(827)
    reference = pbamo._pair_support_maps
    for _ in range(50):
        lits = list(range(1, 31))
        rng.shuffle(lits)
        weights = [rng.randrange(1, 10) for _ in lits]
        maximal = [lits[:8], lits[8:17], lits[17:25]]
        amo = maximal + [rng.sample(g, 4) for g in maximal]
        eo = [rng.sample(g, 3) for g in maximal]
        rng.shuffle(amo)
        pair, eopair, neighbors = reference(lits, amo, eo)
        expected = (
            pbamo._baseline_overlap_partition(lits, neighbors)
            if policy == pbamo.OverlapPolicy.baseline_paper
            else pbamo._DynamicOverlapPartition(
                lits, dict(zip(lits, weights)), pair, eopair, neighbors
            ).partition()
        )

        def reject(*args):
            raise AssertionError("nested cliques expanded into pairs")

        monkeypatch.setattr(pbamo, "_pair_support_maps", reject)
        assert (
            pbamo.choose_overlap_partition(
                lits, weights, amo_groups=amo, eo_groups=eo, policy=policy
            )
            == expected
        )
    n = 20000
    lits = list(range(1, n + 1))
    assert pbamo.choose_overlap_partition(
        lits, [1] * n, amo_groups=[lits, lits[: n // 2]], policy=policy
    ) == [lits]


def test_rggt_equality_leaf_thresholds_linear():
    from hermax.internal import _pbamo

    n = 1000
    lits = list(range(1, 2 * n + 1))
    weights = list(range(1, n + 1)) * 2
    clauses, top = _pbamo.encode_eq(
        list(zip(lits, weights)), [lits[:n], lits[n:]], n + 1, 2 * n, "rggt", False
    )
    assert top == 4 * n - 4
    assert len(clauses) <= 8 * n
    with Solver(bootstrap_with=clauses) as solver:
        # External AMOs are satisfied by these complete input assignments.
        for pair in [(1, 2 * n), (n, n + 1), (1, n + 1), (1, 2 * n - 1)]:
            ass = [lit if lit in pair else -lit for lit in lits]
            assert solver.solve(assumptions=ass) == (sum(weights[l - 1] for l in pair) == n + 1)


def test_ggpw_identical_bit_columns_share_signals():
    from hermax.internal import _pbamo

    n = 100
    lits = list(range(1, 2 * n + 1))
    weights = [(1 << 32) - 1] * (2 * n - 1) + [(1 << 32) - 2]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), [lits[:n], lits[n:]], (1 << 32) - 1, 2 * n, "ggpw", False
    )
    assert len(clauses) < 500
    assert top - 2 * n < 100
    with Solver(bootstrap_with=clauses) as solver:
        for selected in [[], [1], [n + 1], [2 * n], [1, n + 1], [1, 2 * n]]:
            ass = [lit if lit in selected else -lit for lit in lits]
            assert solver.solve(assumptions=ass) == (len(selected) <= 1)

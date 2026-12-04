import pytest

from hermax.encoder.pbamo import PBAMOEnc
from hermax.internal.kmerge import PBConstraintStub


@pytest.mark.parametrize(
    ("lits", "weights", "groups"),
    [
        ([1, 2], [1, 1], [[1, 3]]),  # references a literal outside the PB terms
        ([1, 2], [1, 1], [[0, 1]]),  # contains an invalid DIMACS literal
        ([1, 2], [1, 1], [[1, 1]]),  # does not form a partition
        ([1, 2], [1, 1], [[]]),  # empty group
    ],
)
def test_pbamo_rejects_malformed_group_partitions(lits, weights, groups):
    with pytest.raises((TypeError, ValueError), match="group|partition|literal"):
        PBAMOEnc.leq(
            lits=lits,
            weights=weights,
            groups=groups,
            bound=1,
            encoding="rggt",
        )


def test_pbamo_rejects_duplicate_weighted_literals():
    with pytest.raises((TypeError, ValueError), match="duplicate|literal|terms"):
        PBAMOEnc.leq(
            lits=[1, 1],
            weights=[1, 1],
            groups=[[1], [2]],
            bound=1,
            encoding="rggt",
        )


@pytest.mark.parametrize("method", ["auto_leq", "auto_eq"])
def test_pbamo_auto_methods_reject_invalid_explicit_groups(method):
    with pytest.raises((TypeError, ValueError), match="group|partition|literal"):
        getattr(PBAMOEnc, method)(
            lits=[1, 2],
            weights=[1, 1],
            groups=[[1, 3]],
            bound=1,
        )


def test_pbamo_multi_leq_rejects_misaligned_stub_literals():
    with pytest.raises((TypeError, ValueError), match="literal|core|align"):
        PBAMOEnc.multi_leq(
            lits=[1, 2],
            stubs=[PBConstraintStub(lits=(1, 3), weights=(2, 2), bound=2, op="<=")],
            top_id=2,
        )


@pytest.mark.parametrize("encoder", ["mdd", "gswc", "ggpw", "glpw", "gmto", "rggt"])
@pytest.mark.parametrize("emit_amo", [False, True])
@pytest.mark.parametrize("weights,bound", [([0, 3, 5, 0], 4), ([0, 0, 0, 0], 0)])
def test_zero_weight_terms_preserve_original_amo(encoder, emit_amo, weights, bound):
    from itertools import product
    from pysat.solvers import Solver

    groups = [[1, 2], [3, 4]]
    cnf = PBAMOEnc.leq(
        lits=[1, 2, 3, 4],
        weights=weights,
        groups=groups,
        bound=bound,
        encoding=encoder,
        emit_amo=emit_amo,
        top_id=10,
    )
    assert cnf.nv >= 10
    clauses = list(cnf.clauses)
    if not emit_amo:
        clauses += [[-1, -2], [-3, -4]]
    with Solver(bootstrap_with=clauses) as solver:
        for values in product([False, True], repeat=4):
            expected = sum(w for w, v in zip(weights, values) if v) <= bound
            expected &= not (values[0] and values[1] or values[2] and values[3])
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


@pytest.mark.parametrize("weights,bound", [([0, 3, 5, 0], 3), ([0, 0, 0, 0], 0), ([0, 0, 0, 0], 1)])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_zero_weight_equality_preserves_original_amo(weights, bound, emit_amo):
    from itertools import product
    from pysat.solvers import Solver

    cnf = PBAMOEnc.equals(
        lits=[1, 2, 3, 4], weights=weights, groups=[[1, 2], [3, 4]], bound=bound, emit_amo=emit_amo
    )
    clauses = list(cnf.clauses)
    if not emit_amo:
        clauses += [[-1, -2], [-3, -4]]
    with Solver(bootstrap_with=clauses) as solver:
        for values in product([False, True], repeat=4):
            expected = sum(w for w, v in zip(weights, values) if v) == bound
            expected &= not (values[0] and values[1] or values[2] and values[3])
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )

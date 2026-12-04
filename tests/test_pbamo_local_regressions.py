"""Local PBAMO optimizations: maximum equalities, shared bases and leaf circuits."""

import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.encoder import pbamo
from hermax.encoder._packed import PBAMOEnc as PackedPBAMOEnc
from hermax.encoder._packed import _ModelPBAMOEnc
from hermax.internal import _pbamo
from hermax.internal.kmerge import PBConstraintStub


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
@pytest.mark.parametrize("explicit", [True, False])
def test_maximum_equality_needs_no_pb_backend(monkeypatch, backend, explicit):
    def reject(*args, **kwargs):
        raise AssertionError("maximum equality was routed to a general encoder")

    monkeypatch.setattr(backend, "_encode_eq_prepared", reject)
    monkeypatch.setattr(backend, "_wide_encode", reject)
    n = 500
    lits = list(range(1, 2 * n + 1))
    groups = [lits[:n], lits[n:]]
    cnf = backend.auto_eq(
        lits=lits,
        weights=list(range(1, n + 1)) * 2,
        bound=2 * n,
        **({"groups": groups} if explicit else {"amo_groups": groups}),
    )
    if explicit:
        assert len(cnf.clauses) == 2 * n
        assert cnf.nv == 2 * n
    with Solver(bootstrap_with=cnf.clauses) as solver:
        assert solver.solve(assumptions=[n, 2 * n])
        assert not solver.solve(assumptions=[n - 1, 2 * n])
        assert not solver.solve(assumptions=[-n, 2 * n])


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc, _ModelPBAMOEnc])
def test_maximum_equality_zero_groups_tied_maxima_and_signed_inputs(backend):
    lits = [1, -2, 3, 4, 5, 6]
    weights = [3, 3, 1, 0, 0, 0]
    groups = [[1, -2, 3], [4, 5], [6]]
    cnf = backend.auto_eq(lits=lits, weights=weights, bound=3, groups=groups)
    assert cnf.nv == 6
    assert {tuple(c) for c in cnf.clauses} == {(1, -2), (-3,)}
    with Solver(
        bootstrap_with=list(cnf.clauses) + [[-1, 2], [-1, -3], [2, -3], [-4, -5]]
    ) as solver:
        for values in itertools.product((False, True), repeat=6):
            active = lambda lit: values[abs(lit) - 1] == (lit > 0)
            expected = sum(w for w, l in zip(weights, lits) if active(l)) == 3
            expected &= all(sum(active(l) for l in group) <= 1 for group in groups)
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
def test_maximum_equality_repeated_occurrences(backend):
    cnf = backend.auto_eq(lits=[1, 1, -2], weights=[3, 4, 0], bound=7)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        assert solver.solve(assumptions=[1, 2])
        assert solver.solve(assumptions=[1, -2])
        assert not solver.solve(assumptions=[-1])


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
def test_shared_basis_redundant_and_impossible_before_basis(monkeypatch, backend):
    def reject(*args, **kwargs):
        raise AssertionError("trivial shared-basis constraints constructed a basis")

    monkeypatch.setattr(pbamo, "get_basis", reject)
    lits = (1, 2, 3)
    weights = (2, 3, 4)
    for op, bound, expected in [("<=", 9, []), ("<=", 10, []), ("<=", -1, [[]]), ("==", 10, [[]])]:
        cnf = backend.multi_leq(
            lits, [PBConstraintStub(lits=lits, weights=weights, bound=bound, op=op)], 0
        )
        assert list(map(list, cnf.clauses)) == expected
        assert cnf.nv == 3


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
def test_shared_basis_top_id_never_collides(backend):
    lits = (1, 2, 3)
    stubs = [
        PBConstraintStub(lits=lits, weights=(1, 1, 2), bound=2, op="<="),
        PBConstraintStub(lits=lits, weights=(1, 1, 0), bound=1, op="<="),
    ]
    a = backend.multi_leq(lits, stubs, 0)
    b = backend.multi_leq(lits, stubs, 3)
    assert a.nv == b.nv
    assert list(map(list, a.clauses)) == list(map(list, b.clauses))
    with Solver(bootstrap_with=a.clauses) as solver:
        for values in itertools.product((False, True), repeat=3):
            expected = all(
                sum(w for w, v in zip(stub.weights, values) if v) <= stub.bound for stub in stubs
            )
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


def test_redundant_shared_constraint_retains_original_basis(monkeypatch):
    lits = (1, 2, 3)
    stubs = [
        PBConstraintStub(lits=lits, weights=(2, 3, 4), bound=4, op="<="),
        PBConstraintStub(lits=lits, weights=(1, 3, 2), bound=6, op="<="),
    ]
    original = pbamo.get_basis
    calls = []

    def capture(weights_list, config=None):
        calls.append(tuple(weights_list))
        return original(weights_list, config=config)

    monkeypatch.setattr(pbamo, "get_basis", capture)
    cnf = pbamo.PBAMOEnc.multi_leq(lits, stubs, 3)
    assert calls == [tuple(s.weights for s in stubs)]
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product((False, True), repeat=3):
            expected = sum(w for w, v in zip(stubs[0].weights, values) if v) <= 4
            assert (
                solver.solve(assumptions=[i if v else -i for i, v in enumerate(values, 1)])
                == expected
            )


def test_gmto_repeated_digit_thresholds():
    n = 100
    lits = list(range(1, 2 * n + 2))
    weights = [255] * (n + 1) + [254] * n
    groups = [lits[: n + 1], lits[n + 1 :]]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), groups, 255, len(lits), "gmto", False
    )
    assert len(clauses) < 800
    assert top - len(lits) <= 258
    with Solver(bootstrap_with=clauses) as solver:
        assert solver.solve(assumptions=[1])
        assert solver.solve(assumptions=[2 * n + 1])
        assert not solver.solve(assumptions=[1, 2 * n + 1])


def test_glpw_cached_subtrees():
    # Odd-sized tree with sparse/negative bit columns and many exclusions.
    rng = random.Random(9261)
    n = 65
    lits = [i * rng.choice([-1, 1]) for i in range(1, n + 1)]
    weights = [rng.randrange(1, 64) for _ in lits]
    bound = sum(weights) - 1
    clauses, _ = _pbamo.encode_leq(
        list(zip(lits, weights)), [[l] for l in lits], bound, n, "glpw", False
    )
    with Solver(bootstrap_with=clauses) as solver:
        assert not solver.solve(assumptions=lits)
        for i in range(n):
            assert solver.solve(assumptions=lits[:i] + [-lits[i]] + lits[i + 1 :])


def test_rggt_many_repeated_leaf_terms_preserve_exact_order():
    # Weight 1 is harmless; weights 2..100 have distinct overflow frontiers.
    # Duplicates within a weight bucket must retain their input order.
    lits = list(range(1, 601))
    weights = [i % 100 + 1 for i in range(500)] + list(range(1, 101))
    groups = [lits[:500], lits[500:]]
    clauses, top = _pbamo.encode_leq(
        list(zip(lits, weights)), groups, 101, len(lits), "rggt", False
    )
    assert top == len(lits) + 100
    assert clauses[:5] == [[-2, 601], [-102, 601], [-202, 601], [-302, 601], [-402, 601]]
    with Solver(bootstrap_with=clauses) as solver:
        assert solver.solve(assumptions=[1, 600])
        assert not solver.solve(assumptions=[2, 600])

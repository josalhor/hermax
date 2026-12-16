"""Modulo carry simplification and cardinality semantics regressions."""

from itertools import product
from math import isqrt

import hermax_pycard

import pytest
from pysat.solvers import Solver

from hermax.encoder.card import CardEnc, EncType
from hermax.encoder._packed import CardEnc as PackedCardEnc


@pytest.mark.parametrize(
    "count,bound,aux,clauses",
    [
        (128, 4, 444, 1104),
        (1000, 10, 3402, 9232),
        (1000, 100, 4652, 20380),
    ],
)
def test_subsumed_carry_clause_counts(count, bound, aux, clauses):
    top = count + 11
    cnf, nv = hermax_pycard._kmtotalizer_encode(
        list(range(1, count + 1)), bound, top, max(2, isqrt(bound))
    )
    assert (nv - top, len(cnf)) == (aux, clauses)


@pytest.mark.parametrize("backend", [CardEnc, PackedCardEnc])
@pytest.mark.parametrize("method", ["atmost", "atleast", "equals"])
@pytest.mark.parametrize(
    "lits",
    [
        [1, 2, 3, 4, 5, 6, 7, 8],
        [1, -2, 3, -4, 5, -6, 7, -8],
        [1, 1, -1, 2, -3, 3, 4, 4],
    ],
)
def test_modulo_reduction_preserves_cardinality(backend, method, lits):
    n = max(map(abs, lits))
    for k in range(1, len(lits)):
        formula = getattr(backend, method)(
            lits, bound=k, top_id=n + 10, encoding=EncType.kmtotalizer
        )
        with Solver(name="g3", bootstrap_with=formula.clauses) as solver:
            for signs in product((-1, 1), repeat=n):
                assignment = {i * sign for i, sign in enumerate(signs, 1)}
                count = sum(lit in assignment for lit in lits)
                expected = {"atmost": count <= k, "atleast": count >= k, "equals": count == k}[
                    method
                ]
                assert solver.solve(assumptions=list(assignment)) == expected

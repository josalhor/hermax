"""Factoring nested violations and eliminating root-fixed auxiliaries."""

import itertools

import pytest
from pysat.solvers import Solver

from hermax.internal import _pbamo


def unit_closure(clauses, assumptions):
    known = set(assumptions)
    while True:
        before = len(known)
        for clause in clauses:
            if any(lit in known for lit in clause):
                continue
            remaining = [lit for lit in clause if -lit not in known]
            if not remaining:
                return None
            if len(remaining) == 1:
                known.add(remaining[0])
        if len(known) == before:
            return known


# Before nested-state sharing and root substitution, for the case below.
# Retain a small reference so propagation comparisons do not depend on
# an installed historical native module.
LEGACY = [
    [-18],
    [-7, 13],
    [-8, 13],
    [-6, 13],
    [-7, 14],
    [-8, 14],
    [-13, -4, 15],
    [-14, -3, 15],
    [-14, -5, 15],
    [-13, 16],
    [-4, 16],
    [-3, 16],
    [-5, 16],
    [-14, 17],
    [-4, 17],
    [-3, 17],
    [-5, 17],
    [-15, 18],
    [-16, -1, 18],
    [-17, -2, 18],
]


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_factored_mdd_arithmetic_and_input_propagation(signed, emit_amo):
    lits = [-1, 2, -3, 4, 5, 6, -7, 8] if signed else list(range(1, 9))
    weights = [7, 5, 5, 7, 4, 2, 7, 5]
    groups = [lits[:2], lits[2:5], lits[5:]]
    top_id = 12
    bound = 8
    amos = [[-a, -b] for group in groups for a, b in itertools.combinations(group, 2)]

    def rename(lit):
        if abs(lit) > len(lits):
            return lit
        return lits[abs(lit) - 1] if lit > 0 else -lits[abs(lit) - 1]

    previous = [[rename(lit) for lit in clause] for clause in LEGACY] + amos
    args = (list(zip(lits, weights)), groups, bound, top_id, "mdd", emit_amo)
    clauses, top = _pbamo.encode_leq(*args)
    packed, packed_top = _pbamo._encode_leq_packed(*args)
    assert list(map(tuple, packed)) == list(map(tuple, clauses))
    assert packed_top == top == 16
    assert len(clauses) == 15 + (len(amos) if emit_amo else 0)
    assert all(0 < abs(lit) <= top for row in clauses for lit in row)
    current = clauses if emit_amo else clauses + amos

    # Compare complete UP closure, including root units, rather than only
    # the trail returned by a solver's propagate API.
    for values in itertools.product((-1, 0, 1), repeat=len(lits)):
        assumptions = [i * v for i, v in enumerate(values, 1) if v]
        before = unit_closure(previous, assumptions)
        after = unit_closure(current, assumptions)
        if after is not None:
            assert before is not None
            assert {l for l in before if abs(l) <= len(lits)} <= after

    with Solver(bootstrap_with=current) as solver:
        for values in itertools.product((False, True), repeat=len(lits)):
            active = lambda lit: values[abs(lit) - 1] == (lit > 0)
            expected = sum(w for l, w in zip(lits, weights) if active(l)) <= bound
            expected &= all(sum(active(l) for l in g) <= 1 for g in groups)
            assumptions = [i if v else -i for i, v in enumerate(values, 1)]
            assert solver.solve(assumptions=assumptions) == expected


@pytest.mark.parametrize("lit", [1, -1])
def test_root_elimination_preserves_literal_alias(lit):
    clauses, top = _pbamo.encode_leq([(lit, 5), (2, 7)], [[lit], [2]], 8, 12, "mdd", False)
    assert clauses == [[-lit, -2]]
    assert top == 12

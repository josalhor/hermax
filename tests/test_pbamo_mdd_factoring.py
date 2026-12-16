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


# Original, unfactored transition clauses, before introducing run signals.
# Include a distinct-coefficient case to pin general transition sharing.
_TRANSITION_CASES = [
    (
        5,
        [1, 1, 1],
        2,
        21,
        [
            [-13, 16],
            [-14, 16],
            [-15, 16],
            [-16, -10, 17],
            [-16, -11, 17],
            [-16, -12, 17],
            [-17, -7],
            [-17, -8],
            [-17, -9],
            [-16, 18],
            [-10, 18],
            [-11, 18],
            [-12, 18],
            [-17, 19],
            [-18, -7, 19],
            [-18, -8, 19],
            [-18, -9, 19],
            [-19, -4],
            [-19, -5],
            [-19, -6],
            [-18, 20],
            [-7, 20],
            [-8, 20],
            [-9, 20],
            [-19, 21],
            [-20, -4, 21],
            [-20, -5, 21],
            [-20, -6, 21],
            [-21, -1],
            [-21, -2],
            [-21, -3],
        ],
    ),
    (
        6,
        [100, 101, 102],
        350,
        27,
        [
            [-18, 19],
            [-17, 19],
            [-16, 19],
            [-19, -15, 20],
            [-19, -14, 20],
            [-19, -13, 20],
            [-20, -12, 21],
            [-20, -11, 21],
            [-20, -10, 21],
            [-21, -9],
            [-21, -8],
            [-21, -7],
            [-19, 22],
            [-15, 22],
            [-14, 22],
            [-13, 22],
            [-20, 23],
            [-22, -12, 23],
            [-22, -11, 23],
            [-22, -10, 23],
            [-21, 24],
            [-23, -9, 24],
            [-23, -8, 24],
            [-23, -7, 24],
            [-24, -6],
            [-24, -5],
            [-24, -4],
            [-22, 25],
            [-12, 25],
            [-11, 25],
            [-10, 25],
            [-23, 26],
            [-25, -9, 26],
            [-25, -8, 26],
            [-25, -7, 26],
            [-24, 27],
            [-26, -6, 27],
            [-26, -5, 27],
            [-26, -4, 27],
            [-27, -3],
            [-27, -2],
            [-27, -1],
        ],
    ),
]


@pytest.mark.parametrize("n,weights,bound,old_top,original", _TRANSITION_CASES)
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_transition_sharing_preserves_all_original_variables(
    n, weights, bound, old_top, original, signed, emit_amo
):
    width = len(weights)
    size = n * width
    lits = [(-i if signed and i % 2 else i) for i in range(1, size + 1)]
    groups = [lits[i : i + width] for i in range(0, size, width)]
    amos = [[-a, -b] for group in groups for a, b in itertools.combinations(group, 2)]

    def rename(lit):
        if abs(lit) > size:
            return lit
        return lits[abs(lit) - 1] if lit > 0 else -lits[abs(lit) - 1]

    previous = [[rename(lit) for lit in row] for row in original]
    args = (list(zip(lits, weights * n)), groups, bound, size, "mdd", emit_amo)
    clauses, top = _pbamo.encode_leq(*args)
    packed, packed_top = _pbamo._encode_leq_packed(*args)
    assert list(map(tuple, packed)) == list(map(tuple, clauses))
    assert packed_top == top > old_top
    assert len(clauses) + top < len(previous) + old_top + (len(amos) if emit_amo else 0)
    previous += amos
    if not emit_amo:
        clauses += amos

    # Every old clause survives or is recovered by resolving through a
    # fresh signal. Conversely, assign each signal the OR of its inputs.
    old_rows = {frozenset(row) for row in previous}
    new_rows = {frozenset(row) for row in clauses}
    recovered = set(new_rows)
    for var in range(old_top + 1, top + 1):
        inputs = [row - {var} for row in new_rows if var in row]
        uses = [row - {-var} for row in new_rows if -var in row]
        assert inputs and uses
        assert all(len(row) == 1 and all(abs(l) <= size for l in row) for row in inputs)
        assert all(all(abs(l) <= old_top for l in row) for row in uses)
        recovered.update(a | b for a in inputs for b in uses)
    assert old_rows == {row for row in recovered if all(abs(l) <= old_top for l in row)}

    # Exhaustive zero-, one- and two-variable assumptions, including
    # auxiliary-only assumptions; compare the whole old-variable closure.
    for count in range(3):
        for variables in itertools.combinations(range(1, old_top + 1), count):
            for signs in itertools.product((-1, 1), repeat=count):
                assumptions = [v * sign for v, sign in zip(variables, signs)]
                before = unit_closure(previous, assumptions)
                after = unit_closure(clauses, assumptions)
                assert before == (
                    None if after is None else {l for l in after if abs(l) <= old_top}
                )

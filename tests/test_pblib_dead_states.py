"""Regression coverage for BDD sum intervals and live SWC thresholds."""

import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType


def test_bdd_near_uniform_coefficients():
    # The low bits never affect the inequality, but yield many distinct
    # prefix sums. A reduced BDD only needs the cardinality function.
    n = 12
    base = 1 << (n + 3)
    weights = [base + (1 << i) for i in range(n)] + [base] * n
    cnf = PBEnc.leq(range(1, 2 * n + 1), weights, bound=n * base + base // 2, encoding=EncType.bdd)
    assert len(cnf.clauses) == 287
    assert cnf.nv == 24 + 143
    rng = random.Random(3201)
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for count in (0, n - 1, n, n + 1, 2 * n):
            for _ in range(20):
                chosen = set(rng.sample(range(1, 2 * n + 1), count))
                assert solver.solve(
                    assumptions=[v if v in chosen else -v for v in range(1, 2 * n + 1)]
                ) == (count <= n)


def unit_closure(clauses, assumptions):
    assignment = set(assumptions)
    while True:
        units = set()
        for clause in clauses:
            if any(lit in assignment for lit in clause):
                continue
            remaining = {lit for lit in clause if -lit not in assignment}
            if not remaining:
                return None
            if len(remaining) == 1:
                units.update(remaining)
        if any(-lit in assignment or -lit in units for lit in units):
            return None
        if units <= assignment:
            return assignment
        assignment.update(units)


@pytest.mark.parametrize("bound", [4, 8, 12])
@pytest.mark.parametrize("guards", [[], [6, -7]])
@pytest.mark.parametrize("sign", [1, -1])
def test_pruned_swc_preserves_weighted_input_propagation(bound, guards, sign):
    weights = [1, 2, 3, 4, 5]
    lits = [sign * i for i in range(1, 6)]
    cnf = PBEnc.leq(
        lits, weights, bound=bound, top_id=7, conditionals=guards, encoding=EncType.seqcounter
    )
    clauses = list(cnf.clauses)
    for partial in itertools.product((-1, 0, 1), repeat=5):
        assumptions = [lit * value for lit, value in zip(lits, partial) if value]
        true_sum = sum(w for w, v in zip(weights, partial) if v == 1)
        closure = unit_closure(clauses, [*assumptions, *guards])
        if true_sum > bound:
            assert closure is None
        else:
            assert closure is not None
            for lit, weight, value in zip(lits, weights, partial):
                if value == 0 and true_sum + weight > bound:
                    assert -lit in closure
        if guards:
            disabled = unit_closure(clauses, [*assumptions, -guards[0], guards[1]])
            assert disabled is not None
            assert {lit for lit in disabled if abs(lit) <= 5} == set(assumptions)


def test_pruned_swc_loose_bound_size():
    n = 200
    weights = [1 + i % 4 for i in range(n)]
    cnf = PBEnc.leq(range(1, n + 1), weights, bound=475, encoding=EncType.seqcounter)
    assert len(cnf.clauses) < 10000
    assert cnf.nv - n < 5000

"""BinaryMerge watchdogs share only identical forward counting circuits."""

import itertools
import operator

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType
from tests.test_pblib_dead_states import unit_closure


@pytest.mark.parametrize(
    "method,compare",
    [
        ("leq", operator.le),
        ("geq", operator.ge),
        ("equals", operator.eq),
    ],
)
@pytest.mark.parametrize("encoding", [EncType.binmerge, EncType.lpw])
@pytest.mark.parametrize("guarded", [False, True])
def test_watchdog_sharing_preserves_arithmetic(method, compare, encoding, guarded):
    weights = [3, 5, 7, 11, 13, 3]
    lits = [1, -2, 3, 4, -5, 6]
    guards = [7, -8] if guarded else []
    cnf = getattr(PBEnc, method)(
        lits, weights, bound=19, top_id=8, conditionals=guards, encoding=encoding
    )
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product((False, True), repeat=6):
            assumptions = [lit if value else -lit for lit, value in zip(lits, values)]
            expected = compare(sum(w for w, v in zip(weights, values) if v), 19)
            assert solver.solve(assumptions=assumptions + guards) == expected
            if guards:
                assert solver.solve(assumptions=assumptions + [-7, -8])


def test_lpw_shares_and_trims_repeated_watchdogs():
    weights = [3, 7, 11, 15] * 5
    cnf = PBEnc.leq(range(1, 21), weights, bound=sum(weights) // 2, encoding=EncType.lpw)
    assert len(cnf.clauses) < 14000
    assert cnf.nv - 20 < 3000


@pytest.mark.parametrize("bound", [13, 19, 27])
def test_lpw_input_propagation(bound):
    weights = [3, 5, 7, 11, 13]
    lits = [1, -2, 3, -4, 5]
    cnf = PBEnc.leq(lits, weights, bound=bound, conditionals=[6], encoding=EncType.lpw)
    for partial in itertools.product((-1, 0, 1), repeat=len(lits)):
        assumptions = [lit * value for lit, value in zip(lits, partial) if value]
        true_sum = sum(w for w, v in zip(weights, partial) if v == 1)
        result = unit_closure(cnf.clauses, assumptions + [6])
        if true_sum > bound:
            assert result is None
        else:
            assert result is not None
            for lit, w, v in zip(lits, weights, partial):
                if v == 0 and true_sum + w > bound:
                    assert -lit in result


def test_lpw_realizes_only_consumed_watchdog_thresholds():
    weights = [3, 7, 11, 15] * 5
    cnf = PBEnc.leq(range(1, 21), weights, bound=sum(weights) // 2, encoding=EncType.lpw)
    # Round33 (sharing and truncation alone): 12791 clauses, 2327 aux.
    assert len(cnf.clauses) <= 8100
    assert cnf.nv - 20 <= 1700

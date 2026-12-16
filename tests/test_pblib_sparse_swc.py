"""Exact backward liveness for one-shot sequential weighted counters."""

from itertools import product
from operator import le, ge, eq

import pytest
from pysat.solvers import Solver
from hermax.internal import _pblib, _integer_sum_native


def closure(clauses, assumptions):
    known = set(assumptions)
    while True:
        units = set()
        for clause in clauses:
            if any(lit in known for lit in clause):
                continue
            free = {lit for lit in clause if -lit not in known}
            if not free:
                return None
            if len(free) == 1:
                units.update(free)
        if any(-lit in known or -lit in units for lit in units):
            return None
        if units <= known:
            return known
        known.update(units)


@pytest.mark.parametrize(
    "weights,bound",
    [
        ([101, 100, 101, 100, 101, 100], 301),
        ([71, 65, 53, 47, 31, 19], 99),
        ([64, 32, 16, 8, 4, 1], 73),
    ],
)
@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("comparator", [_pblib.LEQ, _pblib.GEQ, _pblib.BOTH])
def test_sparse_swc_semantics(weights, bound, guarded, comparator):
    lits = [1, -2, 3, -4, 5, -6]
    guards = [7, -8] if guarded else []
    kw = dict(
        wlits=list(zip(lits, weights)),
        comparator=comparator,
        bound=bound,
        top_id=8,
        pb_encoder=_pblib.PB_SWC,
        conditionals=guards,
    )
    clauses, top = _pblib.encode_pb(**kw)
    assert _integer_sum_native.encode_pb(**kw) == (clauses, top)
    compare = {_pblib.LEQ: le, _pblib.GEQ: ge, _pblib.BOTH: eq}[comparator]
    with Solver(name="g4", bootstrap_with=clauses) as solver:
        for values in product((-1, 1), repeat=len(lits)):
            ass = [lit * value for lit, value in zip(lits, values)]
            total = sum(w for w, v in zip(weights, values) if v == 1)
            assert solver.solve(assumptions=ass + guards) == compare(total, bound)
            if guarded:
                assert solver.solve(assumptions=ass + [-guards[0], guards[1]])
    if comparator == _pblib.LEQ:
        for values in product((-1, 0, 1), repeat=len(lits)):
            ass = [lit * value for lit, value in zip(lits, values) if value]
            total = sum(w for w, v in zip(weights, values) if v == 1)
            result = closure(clauses, ass + guards)
            if total > bound:
                assert result is None
            else:
                assert result is not None
                for lit, w, v in zip(lits, weights, values):
                    if v == 0 and total + w > bound:
                        assert -lit in result


def test_sparse_swc_near_uniform_size():
    n = 32
    weights = [1000 + i % 2 for i in range(n)]
    clauses, top = _pblib.encode_pb(
        wlits=list(enumerate(weights, 1)),
        comparator=_pblib.LEQ,
        bound=sum(weights) // 2,
        top_id=n,
        pb_encoder=_pblib.PB_SWC,
        conditionals=[],
    )
    assert len(clauses) < 3000
    assert top - n < 1500

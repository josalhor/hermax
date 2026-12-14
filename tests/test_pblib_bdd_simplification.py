"""One-way BDD node simplification and guarded root elimination."""

import itertools
import operator

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType
from hermax.internal import _pblib, _integer_sum_native


@pytest.mark.parametrize(
    "method,compare",
    [
        ("leq", operator.le),
        ("geq", operator.ge),
        ("equals", operator.eq),
    ],
)
@pytest.mark.parametrize("guard_count", [0, 1, 2, 3, 5])
def test_bdd_simplified_nodes_and_root(method, compare, guard_count):
    lits = [1, -2, 3, -4, 5]
    weights = [3, 5, 7, 11, 13]
    guards = [i if i % 2 else -i for i in range(6, 6 + guard_count)]
    formula = getattr(PBEnc, method)(
        lits,
        weights,
        bound=19,
        top_id=10,
        conditionals=guards,
        encoding=EncType.bdd,
    )
    with Solver(name="g4", bootstrap_with=formula.clauses) as solver:
        for values in itertools.product((False, True), repeat=len(lits)):
            assignment = [lit if value else -lit for lit, value in zip(lits, values)]
            total = sum(w for w, value in zip(weights, values) if value)
            assert solver.solve(assumptions=assignment + guards) == compare(total, 19)
            for i in range(len(guards)):
                disabled = guards[:i] + [-guards[i]] + guards[i + 1 :]
                assert solver.solve(assumptions=assignment + disabled)


@pytest.mark.parametrize("cmp", [_pblib.LEQ, _pblib.GEQ, _pblib.BOTH])
def test_native_integer_bdd_matches_stock_after_simplification(cmp):
    kwargs = dict(
        wlits=[(1, 2), (2, 3), (3, 4), (4, 5)],
        comparator=cmp,
        bound=7,
        top_id=9,
        pb_encoder=_pblib.PB_BDD,
        conditionals=[8, -9],
    )
    assert _integer_sum_native.encode_pb(**kwargs) == _pblib.encode_pb(**kwargs)


@pytest.mark.parametrize("method,clauses,aux", [("leq", 5, 2), ("equals", 11, 4)])
def test_bdd_reduced_terminal_and_root_size(method, clauses, aux):
    formula = getattr(PBEnc, method)(
        [1, 2, 3, 4], [2, 3, 4, 5], bound=7, top_id=8, encoding=EncType.bdd
    )
    assert len(formula.clauses) == clauses
    assert formula.nv == 8 + aux


@pytest.mark.parametrize("encoder", [_pblib.PB_BDD, _pblib.PB_BEST, _pblib.PB_BOUNDED])
def test_bdd_unguarded_root_chain_folding(encoder):
    # The original root assertion forces a private node true. Its
    # unconditional definitions can be emitted without that variable.
    kw = dict(
        wlits=[(1, 2), (2, 3), (3, 4), (4, 5)],
        comparator=_pblib.LEQ,
        bound=7,
        top_id=8,
        pb_encoder=encoder,
        conditionals=[],
    )
    clauses, top = _pblib.encode_pb(**kw)
    assert len(clauses) == 5 and top == 10
    if encoder != _pblib.PB_BOUNDED:  # The integer binding has no bounded selector.
        assert _integer_sum_native.encode_pb(**kw) == (clauses, top)
    with Solver(name="g4", bootstrap_with=clauses) as solver:
        for values in itertools.product((False, True), repeat=4):
            ass = [i if value else -i for i, value in enumerate(values, 1)]
            assert solver.solve(assumptions=ass) == (
                sum(w for w, value in zip([2, 3, 4, 5], values) if value) <= 7
            )

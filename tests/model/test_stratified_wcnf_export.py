"""A standard weighted formula must preserve lexicographic priorities."""

import itertools
import random

import pytest
from pysat.examples.rc2 import RC2

from hermax.formula import WCNF
from hermax.model import Model


def solve_export(m):
    # Exercise serialization, rather than relying on model-only metadata.
    formula = m.to_wcnf()
    formula = WCNF(from_string=formula.to_dimacs())
    with RC2(formula.to_pysat()) as solver:
        raw = solver.compute()
        return None if raw is None else m.decode_model(raw), solver.cost


def test_stratified_export_preserves_strict_priority():
    m = Model()
    x = m.bool("x")
    m.tier_obj.set_lexicographic(~x, 100 * x)
    formula = m.to_wcnf()
    assert dict(zip(map(tuple, formula.soft), formula.wght)) == {
        (x.id,): 101,
        (-x.id,): 100,
    }
    assignment, cost = solve_export(m)
    assert assignment[x] and cost == 100
    with pytest.raises(ValueError, match="tier objectives"):
        m.to_cnf()


def test_stratified_export_and_solve_share_weights(monkeypatch):
    m = Model()
    x = m.int("x", -2, 4)
    y = m.bool("y")
    m.tier_obj.add(2 * x - 3, tier=0)
    m.tier_obj.add(5 * y + x + 7, tier=2)
    m.tier_obj.add(3 * ~y, tier=7)
    before = m.to_wcnf()
    captured = []
    original = Model._solve_with_hermax_solver

    def wrapped(self, *args, **kwargs):
        captured.append(kwargs["formula_override"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Model, "_solve_with_hermax_solver", wrapped)
    result = m.solve(lex_strategy="stratified")
    assert result.tier_costs == [-7, 5, 3]
    assert len(captured) == 1
    assert list(captured[0].hard) == list(before.hard)
    assert list(captured[0].soft) == list(before.soft)
    assert captured[0].wght == before.wght
    assert captured[0].nv == before.nv


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("precision", [None, 2])
def test_export_matches_arithmetic_oracle_with_updates(threshold, precision):
    rng = random.Random(31029)
    for _ in range(20):
        m = Model()
        m.set_integer_binary_threshold(threshold)
        if precision is not None:
            m.set_objective_precision(decimals=precision)
        x = m.int("x", -2, 4)
        y = m.int("y", 1, 3)
        a = m.bool("a")
        m &= x + y + a <= 4
        m &= (x >= 0).only_if(a)
        variables = [x, y, a]
        coefficients = [[rng.randrange(-3, 4) for _ in variables] for _ in range(3)]
        offsets = [rng.randrange(-5, 6) for _ in range(3)]
        expressions = [
            sum(c * v for c, v in zip(cs, variables)) + k for cs, k in zip(coefficients, offsets)
        ]
        handles = [m.tier_obj.add(expr, tier=t) for expr, t in zip(expressions, (0, 3, 7))]
        rows = [
            r
            for r in itertools.product(range(-2, 5), range(1, 4), range(2))
            if sum(r) <= 4 and (not r[2] or r[0] >= 0)
        ]
        for weight in (1, 0, 3):
            m.tier_obj.update(handles[1], weight=weight)

            def oracle(row):
                values = [
                    sum(c * v for c, v in zip(cs, row)) + k for cs, k in zip(coefficients, offsets)
                ]
                values[1] *= weight
                return tuple(values)

            assignment, _ = solve_export(m)
            assert assignment is not None
            row = tuple(assignment[v] for v in variables)
            assert row in rows
            assert oracle(row) == min(map(oracle, rows))
        m.close_incremental()


def test_stratified_export_unsat_and_clear():
    m = Model()
    x = m.bool("x")
    m &= x
    m &= ~x
    m.tier_obj.add(x, tier=0)
    assert solve_export(m)[0] is None
    m.tier_obj.clear()
    assert m.to_wcnf().soft == []


def test_stratified_export_fails_closed_on_scaling_overflow():
    m = Model()
    x, y = m.bool("x"), m.bool("y")
    m.tier_obj.add(x, weight=2**62, tier=0)
    m.tier_obj.add(y, weight=2**62, tier=1)
    with pytest.raises(OverflowError, match="stratification"):
        m.to_wcnf()


@pytest.mark.parametrize("dedup", [False, True])
def test_export_merges_duplicate_soft_units_for_ipamir(dedup):
    from hermax.core.coretrail_py.coretrail_solver import CoreTrailSolver

    m = Model()
    x = m.bool("x")
    m.set_soft_dedup(dedup)
    with pytest.warns(FutureWarning):
        m.obj.add_soft(x, 5)
    m.obj.add(~x, weight=2)
    m.obj.add(x, weight=4)
    formula = m.to_wcnf()
    assert dict(zip(map(tuple, formula.soft), formula.wght)) == {
        (x.id,): 7,
        (-x.id,): 4,
    }
    assert len(formula.soft) == 2
    solver = CoreTrailSolver(formula)
    try:
        assert solver.solve()
        assert solver.get_cost() == 4
        assert m.decode_model(solver.get_model())[x]
    finally:
        solver.close()
    assert m.solve(incremental=False).cost == 4


def test_flat_export_keeps_original_weight_units():
    m = Model()
    x, y = m.bool("x"), m.bool("y")
    m.obj.add(x, weight=10)
    m.obj.add(y, weight=20)
    assert sorted(m.to_wcnf().wght) == [10, 20]
    with m.physical_inspection():
        formula, divisor = m._to_wcnf_for_solver()
    assert sorted(formula.wght) == [1, 2]
    assert divisor == 10


def test_cnf_export_after_clearing_flat_objective():
    m = Model()
    x = m.bool("x")
    m &= x
    m.obj += x
    m.obj.clear()
    assert m.to_cnf().clauses == [[x.id]]
    assert not m.to_wcnf().soft
    m.tier_obj.set_lexicographic(~x, x)
    with pytest.raises(ValueError, match="tier objectives"):
        m.to_cnf()
    m.tier_obj.clear()
    assert m.to_cnf().clauses == [[x.id]]

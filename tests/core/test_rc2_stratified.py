import itertools
import random
from fractions import Fraction

import pytest

from hermax.core.rc2.rc2 import RC2, RC2Stratified
from hermax.formula import WCNF


def _formula(hard, soft):
    formula = WCNF()
    for clause in hard:
        formula.append(clause)
    for clause, weight in soft:
        formula.append(clause, weight=weight)
    return formula


def _cost(model, soft):
    true = set(model)
    return sum(Fraction(w) for clause, w in soft if true.isdisjoint(clause))


@pytest.mark.parametrize("weights", [(1, 2, 3, 5, 8, 20), (0.1, 0.2, 0.3, 0.6, 0.7, 0.9, 1.1)])
def test_stratified_rc2_matches_brute_force(weights):
    # A rounded gap between the bounds must not harden away the optimum.
    rng = random.Random(3)
    for _ in range(400):
        n = rng.randint(2, 6)

        def clause(low):
            return [
                v * rng.choice((1, -1)) for v in rng.sample(range(1, n + 1), rng.randint(low, 2))
            ]

        hard = [clause(2) for _ in range(rng.randint(0, 2 * n))]
        soft = [(clause(1), rng.choice(weights)) for _ in range(rng.randint(0, 9))]
        costs = [
            _cost(model, soft)
            for model in itertools.product(*((-v, v) for v in range(1, n + 1)))
            if all(not set(model).isdisjoint(c) for c in hard)
        ]
        reported = []
        with RC2Stratified(
            _formula(hard, soft), adapt=True, exhaust=True, nohard=False, on_model=reported.append
        ) as rc2:
            model = rc2.compute()
            assert (model is None) == (not costs)
            if model is not None:
                assert all(not set(model).isdisjoint(c) for c in hard)
                assert float(_cost(model, soft)) == pytest.approx(float(min(costs)))
                assert rc2.cost == pytest.approx(float(min(costs)))
        assert all(_cost(m, soft) >= min(costs) for m in reported)


def test_stratified_rc2_checks_hard_clauses_without_softs():
    with RC2Stratified(_formula([[1], [-1]], [])) as rc2:
        assert rc2.compute() is None
    with RC2Stratified(_formula([[1], [-2]], [])) as rc2:
        assert rc2.compute() == [1, -2]


@pytest.mark.parametrize("solver", [RC2, RC2Stratified])
def test_core_trimming_ends_enumeration_cleanly(solver):
    clauses = [[1, -2], [2, 5, -4], [1, -2, 3], [-6, -5, 3], [4, -5, 2], [2, -5], [4, 5, -6]]
    clauses += [[6, 5], [2, 6], [3, 1], [-1, -2], [6, 2], [-2, 4, -5], [6, -2, 4]]
    soft = [([-2, 4, 3], 3), ([6], 20), ([4], 5), ([-6], 2), ([-3], 2)]
    options = {"nohard": True} if solver is RC2Stratified else {}
    with solver(_formula(clauses, soft), solver="g4", exhaust=True, trim=2, **options) as rc2:
        models = list(rc2.enumerate())
    expected = [
        model
        for model in itertools.product(*((-v, v) for v in range(1, 7)))
        if all(not set(model).isdisjoint(c) for c in clauses)
    ]
    assert sorted(map(tuple, models)) == sorted(expected)


@pytest.mark.parametrize("weight", [10, 10.5])
def test_soft_clause_added_before_the_first_solve(weight):
    with RC2Stratified(_formula([[-3], [-1, -2]], [([1], 5), ([2], 1)])) as rc2:
        assert rc2.add_clause([3], weight=weight) == 3
        assert rc2.compute() == [1, -2, -3]
        assert rc2.cost == weight + 1


@pytest.mark.parametrize("nohard", [False, True])
def test_added_unit_moves_to_its_combined_weight_level(nohard):
    formula = _formula([[-1, -2]], [([1], 5), ([2], 1)])
    with RC2Stratified(formula, nohard=nohard) as rc2:
        rc2.add_clause([2], weight=10)
        assert rc2.compute() == [-1, 2]
        assert rc2.cost == 5


def test_stratified_default_preserves_models_for_enumeration():
    formula = _formula([[-1, -2]], [([1], 5), ([2], 1)])
    with RC2Stratified(formula) as rc2:
        assert list(rc2.enumerate()) == [[1, -2], [-1, 2], [-1, -2]]


def test_stratified_new_hard_clause_can_displace_optimum():
    formula = _formula([[-1, -2]], [([1], 5), ([2], 1)])
    with RC2Stratified(formula) as rc2:
        assert rc2.compute() == [1, -2]
        rc2.add_clause([-1])
        assert rc2.compute() == [-1, 2]
        assert rc2.cost == 5

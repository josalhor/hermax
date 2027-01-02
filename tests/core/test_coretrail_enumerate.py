"""Enumeration with CoreTrail, and its isolation from other calls."""

import itertools
import random
import threading

import pytest

pytest.importorskip("hermax.core.coretrail_native")

from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.formula import WCNF
from hermax.incremental import CoreTrail
from hermax.core.rc2.rc2 import RC2


def small_solver():
    solver = CoreTrail()
    solver.add_clause([-1, -2])
    solver.set_soft(1, 3)
    solver.set_soft(2, 1)
    return solver


def solutions(n, hard, soft, assumptions):
    """Yield (model, satisfied soft literals, falsified soft literals, cost)."""
    for bits in itertools.product((-1, 1), repeat=n):
        model = [i * b for i, b in enumerate(bits, 1)]
        lits = set(model)
        if lits.issuperset(assumptions) and all(lits & set(c) for c in hard):
            active = {l: w for l, w in soft.items() if w}
            mss, mcs = lits & set(active), set(active) - lits
            yield model, frozenset(mss), frozenset(mcs), sum(active[l] for l in mcs)


@pytest.mark.parametrize("block, costs", [(0, [1, 3, 4]), (1, [1, 3, 4]), (-1, [1, 3])])
def test_enumeration_is_isolated_and_repeatable(block, costs):
    solver = small_solver()
    for _ in range(2):
        assert [solver.get_cost() for _ in solver.enumerate(block=block)] == costs
        assert solver.get_status() == SolveStatus.UNSAT
        assert solver.solve() and solver.get_model() == [1, -2] and solver.get_cost() == 1


def test_early_stop_keeps_the_last_result():
    solver = small_solver()
    for model in solver.enumerate():
        break
    assert model == solver.get_model() == [1, -2]
    assert solver.get_cost() == 1 and solver.val(1) == 1
    solver.set_soft(1, 0)
    assert solver.solve() and solver.get_model() == [-1, 2] and solver.get_cost() == 0


def test_all_weights_zero():
    solver = small_solver()
    solver.set_soft(1, 0)
    solver.set_soft(2, 0)
    assert len(list(solver.enumerate(block=-1))) == 1
    assert len(list(solver.enumerate())) == 3
    solver.set_soft(1, 3)
    assert solver.solve() and solver.get_cost() == 0


@pytest.mark.parametrize("seed", range(60))
def test_random_sequences_match_brute_force(seed, tmp_path):
    rng = random.Random(seed)
    n, hard, soft, solver = 5, [], {}, CoreTrail()
    solver.solver.reserve_vars(n)
    for step in range(8):
        for _ in range(2):
            lit = rng.randint(1, n) * rng.choice((-1, 1))
            soft[lit] = rng.choice((0, 1, 2, 5, 0.5))
            solver.set_soft(lit, soft[lit])
        if rng.random() < 0.4:
            hard.append([v * rng.choice((-1, 1)) for v in rng.sample(range(1, n + 1), 3)])
            solver.add_clause(hard[-1])
        assumptions = [v * rng.choice((-1, 1)) for v in rng.sample(range(1, n + 1), step % 2)]
        optimum = min((s[3] for s in solutions(n, hard, soft, [])), default=None)
        expected = {tuple(s[0]): s for s in solutions(n, hard, soft, assumptions)}
        block = rng.choice((-1, 0, 1))
        limit = rng.choice((None, None, 1, 3))

        found = []
        for model in solver.enumerate(block=block, assumptions=assumptions):
            found.append(expected[tuple(model)])
            assert solver.get_cost() == pytest.approx(found[-1][3])
            if rng.random() < 0.3:
                assert solver.solve() and solver.get_cost() == pytest.approx(optimum)
            if len(found) == limit:
                break
        costs = [s[3] for s in found]
        assert costs == sorted(costs)
        if len(found) != limit:
            for s in expected.values():
                if block == 0:
                    assert s in found
                elif block == 1:
                    assert any(s[1] <= f[1] for f in found)
                else:
                    assert any(s[2] >= f[2] for f in found)
        keys = [{0: tuple(s[0]), 1: s[1], -1: s[2]}[block] for s in found]
        assert len(set(keys)) == len(keys)

        if rng.random() < 0.3:
            solver.save(tmp_path / "state")
            solver.close()
            solver = CoreTrail.load(tmp_path / "state")
        assert solver.solve() == (optimum is not None)
        if optimum is not None:
            assert solver.get_cost() == pytest.approx(optimum)


@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("seed", range(10))
def test_soft_clauses_of_a_formula_match_rc2(seed, reload, tmp_path):
    # A model must not be reported again with an unnecessary relaxation.
    rng, n, wcnf = random.Random(seed), 5, WCNF()
    clause = lambda: [v * rng.choice((-1, 1)) for v in rng.sample(range(1, n + 1), 3)]
    for v in range(1, n + 1):
        wcnf.append([v, -v])
    for _ in range(3):
        wcnf.append(clause())
    for _ in range(4):
        wcnf.append(clause(), weight=rng.randint(1, 4))
    solver = CoreTrail(wcnf)
    if reload:
        solver.save(tmp_path / "state")
        solver = CoreTrail.load(tmp_path / "state")
    for block in (0, 1, -1):
        expected = []
        rc2 = RC2(wcnf)
        for model in rc2.enumerate(block=block):
            expected.append((rc2.cost, tuple(model[:n]) if block == 0 else ()))
        found = [
            (solver.get_cost(), tuple(model[:n]) if block == 0 else ())
            for model in solver.enumerate(block=block)
        ]
        assert sorted(found) == sorted(expected)


def test_saved_during_an_enumeration(tmp_path):
    solver = small_solver()
    iterator = solver.enumerate()
    next(iterator)
    solver.save(tmp_path / "state")
    copy = CoreTrail.load(tmp_path / "state")
    assert copy.solve() and copy.get_cost() == 1
    assert sum(1 for _ in copy.enumerate()) == 3
    assert [solver.get_cost() for _ in iterator] == [3, 4]


def test_internal_variables_do_not_use_up_user_variables():
    solver = small_solver()
    iterator = solver.enumerate()
    assert next(iterator) == [1, -2]
    assert solver.num_vars == 2
    # The next free number belongs to the user, also during an enumeration.
    assert solver.new_var() == 3
    solver.add_clause([3])
    solver.add_clause([-4])
    assert [(m, solver.get_cost()) for m in iterator] == [([-1, 2, 3, -4], 3), ([-1, -2, 3, -4], 4)]
    for lit in (3, -4):
        assert solver.solve(assumptions=[lit]) and solver.get_model() == [1, -2, 3, -4]
    assert not solver.solve(assumptions=[-3])
    assert not solver.solve(assumptions=[4])


def test_interleaved_enumerations():
    solver = small_solver()
    pairs = zip(solver.enumerate(), solver.enumerate())
    assert [a == b for a, b in pairs] == [True] * 3


def test_stop_request_ends_the_iteration():
    solver, n = CoreTrail(), 12
    var = lambda p, h: p * n + h + 1
    for p in range(n + 1):
        relax = (n + 1) * n + p + 1
        solver.add_soft_relaxed([var(p, h) for h in range(n)], 1, relax)
    for h in range(n):
        for p, q in itertools.combinations(range(n + 1), 2):
            solver.add_clause([-var(p, h), -var(q, h)])
    timer = threading.Timer(0.2, solver.solver.request_stop)
    timer.start()
    assert list(solver.enumerate()) == []
    timer.join()
    assert solver.get_status() in (SolveStatus.INTERRUPTED, SolveStatus.INTERRUPTED_SAT)


def test_invalid_use():
    solver = small_solver()
    for block in (2, True, None):
        with pytest.raises(ValueError):
            solver.enumerate(block=block)
    with pytest.raises(ValueError):
        solver.enumerate(assumptions=[0])
    iterator = solver.enumerate()
    next(iterator)
    solver.close()
    with pytest.raises(RuntimeError):
        next(iterator)
    with pytest.raises(RuntimeError):
        solver.enumerate()

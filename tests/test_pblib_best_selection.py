"""Automatic selection weighs BDD propagation against binary-merge size."""

import random
from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType

METHODS = ("leq", "geq", "equals")


def _encode(method, weights, bound, encoding, conditionals=()):
    n = len(weights)
    return getattr(PBEnc, method)(
        list(range(1, n + 1)),
        weights,
        bound=bound,
        top_id=n + 2,
        conditionals=list(conditionals),
        encoding=encoding,
    )


def _size(*args):
    return len(_encode(*args).clauses)


@pytest.mark.parametrize("method", METHODS)
def test_best_uses_bdd_up_to_three_times_binary_merge(method):
    rng = random.Random(3)
    chosen = set()
    for n in (6, 12, 18, 24, 30, 40, 60):
        for top in (10, 100, 1000):
            if n * top > 6000:
                continue
            weights = [rng.randint(1, top) for _ in range(n)]
            bound = sum(weights) // 2
            merge = _encode(method, weights, bound, EncType.binmerge)
            best = _encode(method, weights, bound, EncType.best)
            if list(best.clauses) == list(merge.clauses):
                # A guard-free root lets the BDD drop a few counted clauses.
                assert _size(method, weights, bound, EncType.bdd) > 2.5 * len(merge.clauses)
                chosen.add("merge")
            else:
                bdd = _encode(method, weights, bound, EncType.bdd)
                assert list(best.clauses) == list(bdd.clauses)
                assert len(best.clauses) <= 3 * len(merge.clauses)
                chosen.add("bdd")
    assert chosen == {"bdd", "merge"}


@pytest.mark.parametrize("method", METHODS)
def test_best_stays_compact_past_the_old_estimate_limit(method):
    weights = [1 + i % 97 for i in range(760)]
    assert _size(method, weights, 20 * 760, EncType.best) < 400_000


@pytest.mark.parametrize("encoding", [EncType.best, EncType.binmerge, EncType.seqcounter])
@pytest.mark.parametrize("guarded", [False, True])
def test_split_equality_is_exact(encoding, guarded):
    rng = random.Random(8)
    for _ in range(20):
        n = rng.randint(3, 8)
        weights = [rng.randint(1, 90) for _ in range(n)]
        bound = sum(w for w in weights if rng.random() < 0.5)
        guards = [n + 1, -(n + 2)] if guarded else []
        cnf = _encode("equals", weights, bound, encoding, guards)
        with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
            for values in product((0, 1), repeat=n):
                fixed = [i if v else -i for i, v in enumerate(values, 1)]
                expected = sum(w * v for w, v in zip(weights, values)) == bound
                assert solver.solve(assumptions=fixed + guards) == expected
                if guarded:
                    assert solver.solve(assumptions=fixed + [-guards[0]])


def test_sequential_equality_is_never_larger_than_its_halves():
    def sizes(weights, bound):
        halves = sum(_size(m, weights, bound, EncType.seqcounter) for m in ("leq", "geq"))
        return _size("equals", weights, bound, EncType.seqcounter), halves

    weights = [1 + i * 7 % 20 for i in range(30)]
    equality, halves = sizes(weights, sum(weights) // 2)
    assert equality == halves

    rng = random.Random(1)
    smaller = 0
    for _ in range(200):
        weights = [rng.randint(1, 60) for _ in range(rng.randint(3, 8))]
        # Preprocessing fixes literals heavier than either side of the bound,
        # after which separately encoded halves are different constraints.
        if 2 * max(weights) > sum(weights):
            continue
        bound = rng.randint(max(weights), sum(weights) - max(weights))
        equality, halves = sizes(weights, bound)
        assert equality <= halves
        smaller += equality < halves
    assert smaller

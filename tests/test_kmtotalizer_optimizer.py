"""Exact modulus search, cost accounting and native integration regressions."""

from collections import Counter
from functools import lru_cache
from itertools import product
from math import isqrt
import random

import pytest
import hermax_pycard as native
from pysat.solvers import Solver
from hermax.encoder.card import CardEnc, EncType
from hermax.encoder._packed import CardEnc as PackedCardEnc
from hermax.encoder._cardinality_policy import modulo_size


def key(p, s):
    v, *c = s
    return sum(c), v, sum(i * x for i, x in enumerate(c, 1)), p


def recurrence(n, k, p):
    # Independent recursive reference, not the native level-multiplicity algorithm.
    def tri(t):
        return max(t, 0) * max(t - 1, 0) // 2

    def pairs(a, b, t):
        return tri(t) - tri(t - a) - tri(t - b) + tri(t - a - b)

    @lru_cache(None)
    def visit(s):
        if s < 2:
            return (0, 0, 0, 0, 0)
        a, b = (s + 1) // 2, s // 2
        v, c1, c2, c3, c4 = map(sum, zip(visit(a), visit(b)))
        if s < p:
            return v + s, c1, c2 + s, c3 + a * b, c4
        u, x, y = (min(j // p, k // p) for j in (s, a, b))
        r, t = min(a, p - 1), min(b, p - 1)
        low = pairs(r, t, p - 1)
        good, under = pairs(x, y, u), pairs(x, y, u - 1)
        axes = min(x, max(0, u - 1)) + min(y, max(0, u - 1))
        return (
            v + u + p,
            c1 + (u == 0),
            c2 + (u > 0) + 2 * (x + y) - axes + x * y - good,
            c3 + r + t + r * t - low + axes + 2 * good - under,
            c4 + low + under,
        )

    v, c1, c2, c3, c4 = visit(n)
    comp = p - 1 - k % p
    return v, c1 + (comp if k < p else 0), c2 + (comp if k >= p else 0), c3, c4


def widths(clauses, top, floor):
    c = Counter(map(len, clauses))
    return top - floor, *(c[i] for i in range(1, 5))


def test_nonunimodal_and_known_optima():
    for n, k, expected in [(15, 8, 3), (128, 64, 6), (1000, 100, 6), (10000, 5000, 23)]:
        p, s = native._kmtotalizer_optimum(n, k)
        assert p == expected
        assert s == recurrence(n, k, p)


@pytest.mark.parametrize("n", range(3, 129))
def test_exhaustive_search(n):
    for k in range(1, n - 1):
        p, s = native._kmtotalizer_optimum(n, k)
        assert (p, s) == min(
            ((q, native._kmtotalizer_cost(n, k, q)) for q in range(2, n + 1)),
            key=lambda pair: key(*pair),
        )


def test_random_exhaustive_search():
    rng = random.Random(43)
    for _ in range(400):
        n = rng.randrange(129, 4129)
        k = rng.randrange(1, n - 1)
        p, s = native._kmtotalizer_optimum(n, k)
        assert (p, s) == min(
            ((q, native._kmtotalizer_cost(n, k, q)) for q in range(2, n + 1)),
            key=lambda pair: key(*pair),
        )


@pytest.mark.parametrize(
    "n", [3, 4, 5, 7, 8, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 257]
)
def test_independent_cost_recurrence(n):
    for k in range(1, n - 1):
        for p in {2, n, max(2, isqrt(k)), min(n, k + 1), max(2, n // 2), max(2, n // 2 + 1)}:
            assert native._kmtotalizer_cost(n, k, p) == recurrence(n, k, p)


@pytest.mark.parametrize("n", range(3, 15))
def test_every_modulus_matches_native_cnf(n):
    for k in range(1, n - 1):
        for p in range(2, n + 1):
            clauses, top = native._kmtotalizer_encode(list(range(1, n + 1)), k, n + 11, p)
            assert widths(clauses, top, n + 11) == native._kmtotalizer_cost(n, k, p)
            assert all(1 <= abs(l) <= top for c in clauses for l in c)


@pytest.mark.parametrize("backend", [CardEnc, PackedCardEnc])
@pytest.mark.parametrize("n", [3, 4, 5, 7, 8, 15, 16, 17, 31, 32, 33, 65, 128, 257, 1000])
def test_public_prediction_and_selected_cnf(backend, n):
    for k in sorted({1, 2, 3, n // 4, n // 2, n - 2} & set(range(1, n - 1))):
        lits = [i if i % 2 else -i for i in range(1, n + 1)]
        floor = n + 17
        p, s = native._kmtotalizer_optimum(n, k)
        forced, top = native._kmtotalizer_encode(lits, k, floor, p)
        cnf = backend.atmost(lits, bound=k, top_id=floor, encoding=EncType.kmtotalizer)
        assert list(map(tuple, cnf.clauses)) == list(map(tuple, forced))
        assert cnf.nv == top
        assert widths(cnf.clauses, cnf.nv, floor) == s
        assert modulo_size(n, k) == (s[0], sum(s[1:]))
        dual = backend.atleast(
            [-v for v in lits], bound=n - k, top_id=floor, encoding=EncType.kmtotalizer
        )
        assert list(map(tuple, dual.clauses)) == list(map(tuple, forced))
        assert dual.nv == top


@pytest.mark.parametrize("n", range(3, 10))
def test_all_moduli_semantics(n):
    for k in range(1, n - 1):
        for p in range(2, n + 1):
            cnf, _ = native._kmtotalizer_encode(list(range(1, n + 1)), k, n, p)
            with Solver(name="g3", bootstrap_with=cnf) as solver:
                for bits in product((-1, 1), repeat=n):
                    assert solver.solve(assumptions=[i * b for i, b in enumerate(bits, 1)]) == (
                        bits.count(1) <= k
                    )


def test_large_estimates_without_cnf_allocation():
    for n, k in [(100000000, 50000000), (2**31 - 1, 2**30), (2**31 - 1, 2**31 - 3), (2**31 - 1, 1)]:
        p, s = native._kmtotalizer_optimum(n, k)
        assert 2 <= p <= n and s == recurrence(n, k, p)
        assert key(p, s) <= key(max(2, isqrt(k)), recurrence(n, k, max(2, isqrt(k))))
        for q in (2, 3, n // 2, n, max(2, isqrt(k)), p):
            assert native._kmtotalizer_cost(n, k, q) == recurrence(n, k, q)


@pytest.mark.parametrize("args", [(2, 1), (3, 0), (3, 2), (-1, 1), (2**31, 1), (4, -1)])
def test_invalid_optimizer_arguments(args):
    with pytest.raises((ValueError, OverflowError)):
        native._kmtotalizer_optimum(*args)


@pytest.mark.parametrize("args", [(4, 2, 0), (4, 2, 1), (4, 2, 5), (4, 2, -1), (4, 0, 2)])
def test_invalid_cost_arguments(args):
    with pytest.raises((ValueError, OverflowError)):
        native._kmtotalizer_cost(*args)


@pytest.mark.parametrize(
    "args",
    [
        ([1, 2, 3], 1, 2, 2),
        ([1, 0, 3], 1, 3, 2),
        ([1, 2, 3], 1, 2**31 - 1, 2),
        ([1, 2, 3], 1, 3, 4),
    ],
)
def test_invalid_forced_encoding(args):
    with pytest.raises((ValueError, OverflowError)):
        native._kmtotalizer_encode(*args)


@pytest.mark.parametrize("packed", [False, True])
def test_public_auxiliary_overflow(packed):
    f = native._encode_atmost_packed if packed else native.encode_atmost
    with pytest.raises(OverflowError):
        f([1, 2, 3, 4], 2, 2**31 - 2, 8, 0)


def test_known_propagation_improvement():
    # k=2, p=3 yields a truncated ordinary totalizer with carry forbidden.
    n, k = 16, 2
    p, _ = native._kmtotalizer_optimum(n, k)
    assert p == 3
    cnf, _ = native._kmtotalizer_encode(list(range(1, n + 1)), k, n, p)
    with Solver(name="g3", bootstrap_with=cnf) as solver:
        for i in range(1, n + 1):
            for j in range(i + 1, n + 1):
                ok, props = solver.propagate(assumptions=[i, j])
                assert ok and {-x for x in range(1, n + 1) if x not in (i, j)} <= set(props)


@pytest.mark.parametrize("as_iter", [False, True])
@pytest.mark.parametrize("bad", [2**31, -(2**31), 2**32 + 1, 2**100, -(2**100)])
def test_native_literal_range(as_iter, bad):
    lhs = [1, 2, bad, 3]
    for encode in (
        lambda xs: native._kmtotalizer_encode(xs, 2, 10, 2),
        lambda xs: native.encode_atmost(xs, 2, 10, 8, 0),
        lambda xs: native._encode_atmost_packed(xs, 2, 10, 8, 0),
    ):
        with pytest.raises((ValueError, OverflowError)):
            encode(iter(lhs) if as_iter else lhs)


def test_propagation_distribution():
    # Compare fresh unit propagation, not a solver after learned clauses.
    def propagate(s, assumptions, n):
        ok, props = s.propagate(assumptions=assumptions)
        return ok, {v for v in props if abs(v) <= n} if ok else set()

    counts = Counter()
    for n in range(3, 10):
        for k in range(1, n - 1):
            p, _ = native._kmtotalizer_optimum(n, k)
            old = max(2, isqrt(k))
            old_cnf, _ = native._kmtotalizer_encode(range(1, n + 1), k, n, old)
            new_cnf, _ = native._kmtotalizer_encode(range(1, n + 1), k, n, p)
            with (
                Solver(name="g3", bootstrap_with=old_cnf) as a,
                Solver(name="g3", bootstrap_with=new_cnf) as b,
            ):
                for bits in product((-1, 0, 1), repeat=n):
                    if bits.count(1) < k:
                        continue
                    assumptions = [i * v for i, v in enumerate(bits, 1) if v]
                    x, y = propagate(a, assumptions, n), propagate(b, assumptions, n)
                    if x == y:
                        counts["tie"] += 1
                    elif (x[0] and not y[0]) or (x[0] and y[0] and x[1] < y[1]):
                        counts["gain"] += 1
                    elif (not x[0] and y[0]) or (x[0] and y[0] and y[1] < x[1]):
                        counts["loss"] += 1
                    else:
                        counts["mixed"] += 1
    assert counts == {"gain": 17419, "tie": 65177, "loss": 952}


def test_random_signed_and_repeated_literals():
    rng = random.Random(431)
    for _ in range(200):
        n = rng.randrange(3, 25)
        nv = rng.randrange(1, min(n, 8) + 1)
        lits = [rng.choice((-1, 1)) * rng.randint(1, nv) for _ in range(n)]
        k = rng.randrange(1, n - 1)
        p, s = native._kmtotalizer_optimum(n, k)
        cnf, top = native._kmtotalizer_encode(iter(lits), k, nv + 13, p)
        assert widths(cnf, top, nv + 13) == s
        with Solver(name="g3", bootstrap_with=cnf) as solver:
            for bits in product((-1, 1), repeat=nv):
                assumptions = [i * v for i, v in enumerate(bits, 1)]
                assert solver.solve(assumptions=assumptions) == (
                    sum(l in assumptions for l in lits) <= k
                )


def test_id_budget_preserves_encodable_constraints():
    # The default clause optimum has more auxiliaries than the old modulus.
    n, k = 128, 15
    p, stats = native._kmtotalizer_optimum(n, k)
    old = native._kmtotalizer_cost(n, k, max(2, isqrt(k)))
    assert stats[0] > old[0]
    budget = old[0]
    floor = 2**31 - 1 - budget
    expected = min(
        (
            (q, native._kmtotalizer_cost(n, k, q))
            for q in range(2, n + 1)
            if native._kmtotalizer_cost(n, k, q)[0] <= budget
        ),
        key=lambda pair: key(*pair),
    )
    assert native._kmtotalizer_optimum(n, k, budget) == expected
    for encode in (native.encode_atmost, native._encode_atmost_packed):
        clauses, top = encode(list(range(1, n + 1)), k, floor, 8, 0)
        assert widths(clauses, top, floor) == expected[1]
        assert top <= 2**31 - 1


@pytest.mark.parametrize("n", range(3, 25))
def test_id_constrained_search(n):
    for k in range(1, n - 1):
        candidates = [(p, native._kmtotalizer_cost(n, k, p)) for p in range(2, n + 1)]
        budgets = sorted({s[0] for _, s in candidates})
        for budget in {budgets[0] - 1, budgets[0], budgets[len(budgets) // 2], budgets[-1]}:
            feasible = [pair for pair in candidates if pair[1][0] <= budget]
            if feasible:
                assert native._kmtotalizer_optimum(n, k, budget) == min(
                    feasible, key=lambda pair: key(*pair)
                )
            else:
                with pytest.raises(OverflowError):
                    native._kmtotalizer_optimum(n, k, budget)


@pytest.mark.parametrize("packed", [False, True])
def test_exact_last_variable_id(packed):
    n, k = 16, 8
    p, s = native._kmtotalizer_optimum(n, k)
    floor = 2**31 - 1 - s[0]
    encode = native._encode_atmost_packed if packed else native.encode_atmost
    clauses, top = encode(list(range(1, n + 1)), k, floor, 8, 0)
    assert top == 2**31 - 1
    assert widths(clauses, top, floor) == s

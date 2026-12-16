"""Incremental totalizer owns its auxiliary IDs, not all IDs below top."""

from itertools import product
import random

import pytest
from pysat.solvers import Solver
from hermax.encoder.card import ITotalizer
from hermax.encoder._packed import ITotalizer as Packed


@pytest.fixture(params=[ITotalizer, Packed])
def cls(request):
    return request.param


def state(t):
    return (
        t.top_id,
        t.ubound,
        tuple(t.lits),
        tuple(t.rhs),
        t.nof_new,
        t.cnf.nv,
        tuple(map(tuple, t.cnf.clauses)),
    )


def arithmetic(t, history=()):
    inputs = sorted({abs(v) for v in t.lits})
    with Solver(name="g3", bootstrap_with=t.cnf.clauses) as s:
        for bits in product((-1, 1), repeat=len(inputs)):
            a = [v * b for v, b in zip(inputs, bits)]
            for lits, rhs in [*history, (t.lits, t.rhs)]:
                count = sum(v in a for v in lits)
                for k, v in enumerate(rhs):
                    assert s.solve(assumptions=a + [-v]) == (count <= k)


@pytest.mark.parametrize("bound", [0, 1, 2])
@pytest.mark.parametrize("collision", [3, -3])
def test_old_aux_collision(cls, bound, collision):
    with cls([1, 2], bound) as t:
        saved = state(t)
        with pytest.raises(ValueError, match="auxiliary"):
            t.extend([collision], ubound=1)
        assert state(t) == saved
        arithmetic(t)


def test_fresh_high_input(cls):
    with cls([1, 2], 1) as t:
        saved = (t.lits[:], t.rhs[:])
        t.extend([100], ubound=2)
        assert t.top_id > 100
        arithmetic(t, [saved])


def test_reserved_zero_and_old_rhs(cls):
    with cls([1, 2], 0, top_id=10) as t:
        old = (t.lits[:], t.rhs[:])
        assert t.top_id == 11
        t.extend([3], ubound=1)
        assert len(t.cnf.clauses) == 7
        assert t.nof_new == 5
        arithmetic(t, [old])


def test_reserved_gaps_are_not_auxiliary_ids(cls):
    with cls([1, 2], 0, top_id=10) as t:
        t.increase(1, top_id=30)
        t.extend([10, 20, 29, 30], ubound=2)
        arithmetic(t)
        for v in (11, 31):
            saved = state(t)
            with pytest.raises(ValueError, match="auxiliary"):
                t.extend([-v])
            assert state(t) == saved


def test_merge_aux_overlap(cls):
    with cls([1, 2], 1, top_id=10) as a, cls([3, 4], 1, top_id=10) as b:
        x, y = state(a), state(b)
        with pytest.raises(ValueError, match="auxiliary"):
            a.merge_with(b)
        assert state(a) == x and state(b) == y
        arithmetic(a)
        arithmetic(b)


def test_merge_input_aux_overlap(cls):
    with cls([1, 2], 0, top_id=10) as a, cls([11, 3], 0, top_id=20) as b:
        x, y = state(a), state(b)
        with pytest.raises(ValueError, match="auxiliary"):
            a.merge_with(b)
        assert state(a) == x and state(b) == y


def test_merge_disjoint_ranges_shared_inputs(cls):
    with cls([1, -2], 0, top_id=10) as a, cls([1, 3], 1, top_id=20) as b:
        old = [(a.lits[:], a.rhs[:]), (b.lits[:], b.rhs[:])]
        a.merge_with(b)
        arithmetic(a, old)
        before = state(a)
        with pytest.raises(ValueError):
            a.extend([11])
        assert state(a) == before
        with pytest.raises(ValueError):
            b.increase(5)
        with pytest.raises(ValueError):
            b.extend([5])
        with pytest.raises(ValueError):
            a.merge_with(b)
        b.delete()
        arithmetic(a, old)


def test_self_merge(cls):
    with cls([1, 2], 1) as t:
        saved = state(t)
        with pytest.raises(ValueError):
            t.merge_with(t)
        assert state(t) == saved


def test_noop_delta(cls):
    with cls([1, 2], 1, top_id=10) as t:
        t.extend([1, 2])
        assert t.nof_new == 0
        t.extend([], ubound=0, top_id=30)
        assert t.nof_new == 0 and t.top_id == 30
        t.extend([30], ubound=2)
        arithmetic(t)


def test_empty_extension(cls):
    with cls([], 0, top_id=10) as t:
        t.extend([1, 2], ubound=0)
        assert t.top_id >= 11
        arithmetic(t)


def test_empty_merge(cls):
    with cls([], 0, top_id=10) as a, cls([1, 2], 0, top_id=20) as b:
        old = (b.lits[:], b.rhs[:])
        a.merge_with(b, ubound=1)
        arithmetic(a, [old])
        assert a.nof_new == len(a.cnf.clauses)
        b.delete()
        with cls([], 0, top_id=50) as empty:
            a.merge_with(empty, ubound=2)
            assert a.top_id >= 50
            arithmetic(a, [old])


def test_linear_zero_bound_growth(cls):
    n = 256
    with cls([1, 2], 0, top_id=n) as t:
        for i in range(3, n + 1):
            t.extend([i], ubound=0)
            assert t.nof_new == 2
        assert t.top_id == 2 * n - 1
        assert len(t.cnf.clauses) == 2 * (n - 1)


@pytest.mark.parametrize("bound", [0, 1, 3])
def test_random_valid_histories(cls, bound):
    rng = random.Random(47 + bound)
    for _ in range(30):
        n = 8
        seq = [v * rng.choice((-1, 1)) for v in range(1, n + 1)]
        with cls(seq[:2], bound, top_id=n) as t:
            history = []
            for j in range(2, n, 2):
                history.append((t.lits[:], t.rhs[:]))
                if rng.randrange(2):
                    t.extend(seq[j : j + 2], ubound=rng.randrange(j + 3))
                else:
                    with cls(seq[j : j + 2], rng.randrange(3), top_id=t.top_id) as other:
                        history.append((other.lits[:], other.rhs[:]))
                        t.merge_with(other)
                arithmetic(t, history)
                if rng.randrange(2):
                    old = t.rhs[:]
                    t.increase(rng.randrange(j + 3), top_id=t.top_id + 5)
                    assert old == t.rhs[: len(old)]
                    arithmetic(t, history)


def test_wrapper_native_overflow_rollback(cls):
    with cls([1, 2], 0, top_id=10) as t:
        saved = state(t)
        with pytest.raises(OverflowError):
            t.increase(1, top_id=2**31 - 1)
        assert state(t) == saved
        with pytest.raises(OverflowError):
            t.extend([3], ubound=1, top_id=2**31 - 1)
        assert state(t) == saved
        t.extend([3], ubound=1)
        arithmetic(t)


def test_wrapper_merge_rollback(cls):
    with cls([1, 2], 0, top_id=10) as a, cls([3, 4], 0, top_id=20) as b:
        x, y = state(a), state(b)
        with pytest.raises(OverflowError):
            a.merge_with(b, ubound=1, top_id=2**31 - 1)
        assert state(a) == x and state(b) == y
        a.merge_with(b, ubound=1)
        arithmetic(a)


def test_packed_incremental_never_uses_list_output(cls, monkeypatch):
    import hermax_pycard as native

    def forbidden(*args):
        raise AssertionError("list binding called")

    for name in ("itot_new", "itot_inc", "itot_ext", "itot_mrg"):
        monkeypatch.setattr(native, name, forbidden)
    with cls([1, 2], 0, top_id=10) as t:
        t.increase(1)
        t.extend([3], ubound=2)
        with cls([4, 5], 1, top_id=t.top_id) as b:
            t.merge_with(b)
        arithmetic(t)


def test_publication_failure_invalidates_tree(cls, monkeypatch):
    with cls([1, 2], 0, top_id=10) as t:
        original = t._increase_native

        def fail_after_native(*args):
            original(*args)
            raise MemoryError("publication")

        monkeypatch.setattr(t, "_increase_native", fail_after_native)
        with pytest.raises(MemoryError):
            t.increase(1)
        with pytest.raises(ValueError, match="invalidated"):
            t.extend([3])


def test_merge_publication_failure_invalidates_both(cls, monkeypatch):
    with cls([1, 2], 0, top_id=10) as a, cls([3, 4], 0, top_id=20) as b:
        original = a._merge_native

        def fail_after_native(*args):
            original(*args)
            raise MemoryError("publication")

        monkeypatch.setattr(a, "_merge_native", fail_after_native)
        with pytest.raises(MemoryError):
            a.merge_with(b, ubound=1)
        for obj in (a, b):
            with pytest.raises(ValueError, match="invalidated"):
                obj.increase(2)

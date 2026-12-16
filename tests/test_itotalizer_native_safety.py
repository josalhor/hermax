import sys, signal
from pathlib import Path
import pytest
import hermax.internal._clauses
import hermax_pycard as baseline
import hermax_pycard as tx


def normal(result):
    if len(result) == 4:
        result = result[1:]
    cs, rhs, top = result
    return list(map(tuple, cs)), rhs, top


def method(op, packed):
    return getattr(tx, ("_itot_" + op + "_packed") if packed else ("itot_" + op))


@pytest.mark.parametrize("op", ["inc", "ext", "mrg"])
def test_overflow_rolls_back(op):
    a, _, ar, at = tx.itot_new([1, 2, 3], 0, 10, 0)
    b, _, br, bt = tx.itot_new([4, 5], 0, at, 0)
    high = 2**31 - 1
    args = {"inc": (a, 2, high, 0), "ext": (a, [6], 2, high, 0), "mrg": (a, b, 2, high, 0)}
    with pytest.raises(OverflowError):
        method(op, True)(*args[op])
    assert normal(tx.itot_inc(a, 0, at, 0)) == ([], ar, at)
    assert normal(tx.itot_inc(b, 0, bt, 0)) == ([], br, bt)
    tx.itot_del(a)
    tx.itot_del(b)


def test_max_id():
    a, cs, rs, top = tx.itot_new([1, 2], 0, 2**31 - 2, 0)
    assert top == 2**31 - 1 and rs == [top]
    with pytest.raises(OverflowError):
        tx.itot_inc(a, 1, top, 0)
    assert normal(tx.itot_inc(a, 0, top, 0)) == ([], rs, top)
    tx.itot_del(a)
    with pytest.raises(OverflowError):
        tx.itot_new([1, 2], 1, 2**31 - 2, 0)


def test_handle_errors():
    a, _, ar, at = tx.itot_new([1, 2], 0, 10, 0)
    with pytest.raises(ValueError):
        tx.itot_mrg(a, a, 1, at, 0)
    with pytest.raises(ValueError):
        tx.itot_inc(a, 1, at - 1, 0)
    with pytest.raises(ValueError):
        tx.itot_ext(a, [at + 1], 1, at, 0)
    assert normal(tx.itot_inc(a, 0, at, 0)) == ([], ar, at)
    b, _, br, bt = tx.itot_new([3, 4], 0, at, 0)
    tx.itot_mrg(a, b, 1, bt, 0)
    with pytest.raises(ValueError):
        tx.itot_inc(b, 1, bt, 0)
    tx.itot_del(b)
    tx.itot_del(b)
    tx.itot_del(a)
    tx.itot_del(a)
    with pytest.raises(ValueError):
        tx.itot_inc(a, 1, bt, 0)


def test_iterator_error_and_reentrancy():
    a, _, ar, at = tx.itot_new([1, 2], 0, 10, 0)

    def bad():
        yield 3
        raise RuntimeError("iterator")

    with pytest.raises(RuntimeError, match="iterator"):
        tx.itot_ext(a, bad(), 1, at, 0)

    def reentrant():
        yield 3
        tx.itot_inc(a, 2, at, 0)

    with pytest.raises(ValueError, match="in progress"):
        tx.itot_ext(a, reentrant(), 1, at, 0)
    assert normal(tx.itot_inc(a, 0, at, 0)) == ([], ar, at)
    tx.itot_del(a)


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="POSIX timer")
def test_real_interrupt():
    n = 4096
    a, _, ar, at = tx._itot_new_packed(range(1, n + 1), 0, n, 0)

    def interrupt(*_):
        # The capsule is protected even while Python signal handlers run.
        with pytest.raises(ValueError, match="in progress"):
            tx.itot_del(a)
        raise KeyboardInterrupt

    prev = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.002)
        with pytest.raises(KeyboardInterrupt):
            tx._itot_inc_packed(a, 2000, at, 1)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
    assert normal(tx.itot_inc(a, 0, at, 0)) == ([], ar, at)
    b, _, _, bt = baseline.itot_new(list(range(1, n + 1)), 0, n, 0)
    assert normal(tx.itot_inc(a, 1, at, 0)) == normal(baseline.itot_inc(b, 1, bt, 0))
    tx.itot_del(a)
    baseline.itot_del(b)


def test_deep_extension_chain():
    n = 40000
    a, _, _, top = tx._itot_new_packed([1], 0, n, 0)
    for i in range(2, n + 1):
        a, cs, rhs, top = tx._itot_ext_packed(a, [i], 0, top, 0)
        assert len(cs) == 2
    cs, rhs, top = tx._itot_inc_packed(a, 1, top, 0)
    assert len(rhs) == 2
    tx.itot_del(a)

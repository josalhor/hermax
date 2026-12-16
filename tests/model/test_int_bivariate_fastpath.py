from __future__ import annotations

import itertools

import pytest

import hermax.model as hm
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
from hermax.model import Model
from hermax.internal import _integer_sum_native as integer_native


OPS = ("<=", "<", ">=", ">", "==")


def _cmp(a: int, op: str, b: int) -> bool:
    if op == "<=":
        return a <= b
    if op == "<":
        return a < b
    if op == ">=":
        return a >= b
    if op == ">":
        return a > b
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    raise ValueError(op)


def _solve(m: Model):
    return m.solve()


@pytest.mark.parametrize("a", [-3, -2, -1, 1, 2, 3])
@pytest.mark.parametrize("b", [-3, -2, -1, 1, 2, 3])
@pytest.mark.parametrize("op", OPS)
def test_bivariate_int_fastpath_matches_bruteforce_small_same_domain(a: int, b: int, op: str):
    if a == 0 or b == 0:
        pytest.skip("Need exactly two active integer variables")
    for c in range(-10, 11):
        # Corners plus an interior point catch sign and threshold mistakes
        # without turning this broad coefficient sweep into a huge test.
        for xv, yv in ((0, 0), (0, 4), (4, 0), (2, 2)):
            m = Model()
            x = m.int("x", 0, 4)
            y = m.int("y", 0, 4)
            m &= _build_expr(x, y, a, b, op, c)
            m &= x == xv
            m &= y == yv
            assert _solve(m).ok == _cmp(a * xv + b * yv, op, c), (a, b, op, c, xv, yv)


@pytest.mark.parametrize("op", ["<=", ">=", "=="])
def test_bivariate_int_fastpath_matches_bruteforce_shifted_domains(op: str):
    a, b = 2, -3
    for c in range(-20, 21):
        for xv, yv in ((-2, 5), (-2, 9), (3, 5), (0, 7)):
            m = Model()
            x = m.int("x", -2, 3)
            y = m.int("y", 5, 9)
            m &= _build_expr(x, y, a, b, op, c)
            m &= x == xv
            m &= y == yv
            assert _solve(m).ok == _cmp(a * xv + b * yv, op, c), (op, c, xv, yv)


def test_bivariate_int_not_equal_fallback_semantics():
    # '!=' is intentionally excluded from bivariate fast path; fallback must be sound.
    dom = range(-2, 3)
    expected = any((2 * xv - 3 * yv) != 1 for xv, yv in itertools.product(dom, dom))
    m = Model()
    x = m.int("x", -2, 2)
    y = m.int("y", -2, 2)
    m &= 2 * x - 3 * y != 1
    r = _solve(m)
    assert r.ok if expected else r.status == "unsat"


@pytest.mark.parametrize(
    "a,b,op,c",
    [
        (1, 1, "<=", 3),
        (2, -3, "<", -1),
        (-2, 1, ">=", 2),
        (3, 2, ">", 4),
        (2, -2, "==", 0),
    ],
)
def test_bivariate_int_fastpath_pointwise_small_domains(a: int, b: int, op: str, c: int):
    """Pin both operands so a satisfiable witness cannot hide a bad cut."""
    for xv, yv in itertools.product(range(-2, 3), range(1, 6)):
        m = Model()
        x = m.int("x", -2, 2)
        y = m.int("y", 1, 5)
        m &= _build_expr(x, y, a, b, op, c)
        m &= x == xv
        m &= y == yv
        assert _solve(m).ok == _cmp(a * xv + b * yv, op, c), (a, b, op, c, xv, yv)


def test_bivariate_int_not_equal_fallback_pointwise_small_domains():
    for xv, yv in itertools.product(range(-2, 3), repeat=2):
        m = Model()
        x = m.int("x", -2, 2)
        y = m.int("y", -2, 2)
        m &= 2 * x - 3 * y != 1
        m &= x == xv
        m &= y == yv
        assert _solve(m).ok == ((2 * xv - 3 * yv) != 1), (xv, yv)


def test_bivariate_int_fastpath_bypasses_pb_and_card_encoders(monkeypatch):
    def fail_card(*args, **kwargs):
        raise AssertionError("CardEnc should not be called for bivariate Int fast path")

    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called for bivariate Int fast path")

    from hermax.encoder._packed import CardEnc as PackedCardEnc

    monkeypatch.setattr(PackedCardEnc, "encode_prepared", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "atmost", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "atleast", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "equals", staticmethod(fail_card))
    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    x = m.int("x", 0, 10)
    y = m.int("y", 0, 10)
    m &= 2 * x + 3 * y <= 17
    m &= x == 1
    m &= y == 5
    r = _solve(m)
    assert r.ok and r[x] == 1 and r[y] == 5


def test_three_ints_still_fall_back_to_pb_encoder(monkeypatch):
    seen = {"pb": 0}
    real_encode = integer_native._encode_pb_packed

    def wrapped_encode(*args, **kwargs):
        seen["pb"] += 1
        assert kwargs["state_limit"] == 20_000
        assert kwargs["clause_limit"] == 40_000
        return real_encode(*args, **kwargs)

    monkeypatch.setattr(integer_native, "_encode_pb_packed", wrapped_encode)

    m = Model()
    x = m.int("x", 0, 5)
    y = m.int("y", 0, 5)
    z = m.int("z", 0, 5)
    m &= x + 2 * y + 3 * z <= 10
    m.compile()  # Exercise the encoder before the three values are fixed.
    m &= x == 1
    m &= y == 1
    m &= z == 2
    r = _solve(m)
    assert r.ok
    assert seen["pb"] >= 1


def test_bivariate_fastpath_handles_infeasible_eq_branch_without_pb(monkeypatch):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    x = m.int("x", 0, 4)
    y = m.int("y", 0, 4)
    m &= 2 * x + 4 * y == 3  # impossible parity
    r = _solve(m)
    assert r.status == "unsat"


def _build_expr(x, y, a: int, b: int, op: str, c: int):
    lhs = a * x + b * y
    if op == "<=":
        return lhs <= c
    if op == "<":
        return lhs < c
    if op == ">=":
        return lhs >= c
    if op == ">":
        return lhs > c
    if op == "==":
        return lhs == c
    raise ValueError(op)


def test_bivariate_int_fastpath_does_not_allocate_point_equality_proxies():
    m = Model()
    x = m.int("x", 0, 10)
    y = m.int("y", 0, 10)
    m.compile()
    top_before = m._top_id()
    hard_before = len(m._hard)

    # Compiling the bivariate fast path should ideally introduce no new helper vars.
    m &= 2 * x + 3 * y <= 17
    m.compile()

    assert len(m._hard) > hard_before
    assert m._top_id() == top_before

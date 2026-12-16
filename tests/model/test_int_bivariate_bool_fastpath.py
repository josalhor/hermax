from __future__ import annotations

import itertools

import pytest

import hermax.model as hm
from hermax.model.compilation.encoders import _EncoderDispatch
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
from hermax.model import Model


def _cmp(lhs: int, op: str, rhs: int) -> bool:
    if op == "<=":
        return lhs <= rhs
    if op == "<":
        return lhs < rhs
    if op == ">=":
        return lhs >= rhs
    if op == ">":
        return lhs > rhs
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    raise ValueError(op)


def _post_rel(m: Model, lhs, op: str, rhs) -> None:
    if op == "<=":
        m &= lhs <= rhs
    elif op == "<":
        m &= lhs < rhs
    elif op == ">=":
        m &= lhs >= rhs
    elif op == ">":
        m &= lhs > rhs
    elif op == "==":
        m &= lhs == rhs
    elif op == "!=":
        m &= lhs != rhs
    else:
        raise ValueError(op)


@pytest.mark.parametrize("op", ["<=", "<", ">=", ">", "==", "!="])
@pytest.mark.parametrize(
    "a,b,w,k",
    [
        (1, 1, 5, 4),
        (2, -1, 7, 3),
        (-1, 2, -4, -1),
    ],
)
@pytest.mark.parametrize("neg_lit", [False, True])
def test_bivariate_bool_fastpath_matches_bruteforce_small_domains(
    op: str, a: int, b: int, w: int, k: int, neg_lit: bool
):
    for xv, yv, bit_value in itertools.product(range(5), range(5), (False, True)):
        m = Model()
        x = m.int("x", 0, 4)
        y = m.int("y", 0, 4)
        bit = m.bool("bit")
        lit = (~bit) if neg_lit else bit
        _post_rel(m, a * x + b * y + w * lit, op, k)
        m &= x == xv
        m &= y == yv
        m &= bit if bit_value else ~bit
        literal_value = int(not bit_value) if neg_lit else int(bit_value)
        expected = _cmp(a * xv + b * yv + w * literal_value, op, k)
        assert m.solve().ok == expected, (op, a, b, w, k, neg_lit, xv, yv, bit_value)


def test_bivariate_bool_fastpath_bypasses_pb_and_card_encoders(monkeypatch):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called for bivariate-int+bool fastpath")

    def fail_card(*args, **kwargs):
        raise AssertionError("CardEnc should not be called for bivariate-int+bool fastpath")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))
    from hermax.encoder._packed import CardEnc as PackedCardEnc

    monkeypatch.setattr(PackedCardEnc, "encode_prepared", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "atmost", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "atleast", staticmethod(fail_card))
    monkeypatch.setattr(CardEnc, "equals", staticmethod(fail_card))

    m = Model()
    x = m.int("x", 0, 4)
    y = m.int("y", 0, 4)
    b = m.bool("b")
    m &= 2 * x - y + 100 * b <= 97
    r = m.solve()
    assert r.ok


def test_bivariate_bool_not_equal_fastpath_behavior():
    # '!=' now uses the bivariate+bool gated fast path.
    m = Model()
    x = m.int("x", 0, 4)
    y = m.int("y", 0, 4)
    b = m.bool("b")
    m &= 2 * x - y + 3 * b != 2
    r = m.solve()
    assert r.ok


def test_dispatch_attempts_bivariate_bool_fastpath(monkeypatch):
    seen = {"hit": 0}
    orig = _EncoderDispatch._try_bivariate_with_bool_fastpath

    def wrapped(*args, **kwargs):
        seen["hit"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(
        _EncoderDispatch, "_try_bivariate_with_bool_fastpath", staticmethod(wrapped)
    )

    m = Model()
    x = m.int("x", 0, 4)
    y = m.int("y", 0, 4)
    b = m.bool("b")
    m &= x + 2 * y + 9 * b <= 10
    _ = m.solve()
    assert seen["hit"] >= 1

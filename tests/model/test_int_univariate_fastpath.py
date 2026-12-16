from __future__ import annotations

import itertools

import pytest

import hermax.model as hm
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
from hermax.model import Model


OPS = ("<=", "<", ">=", ">", "==", "!=")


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


def _constrain_expr(m: Model, x, a: int, op: str, c: int):
    lhs = a * x
    if op == "<=":
        m &= lhs <= c
    elif op == "<":
        m &= lhs < c
    elif op == ">=":
        m &= lhs >= c
    elif op == ">":
        m &= lhs > c
    elif op == "==":
        m &= lhs == c
    elif op == "!=":
        m &= lhs != c
    else:
        raise ValueError(op)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(
    "a,c",
    [
        (1, 5),
        (2, 10),
        (3, 8),
        (-1, -3),
        (-2, 7),
        (5, 0),
    ],
)
def test_univariate_fastpath_matches_bruteforce_small_domains(op: str, a: int, c: int):
    dom = range(0, 7)
    for xv in dom:
        m = Model()
        x = m.int("x", 0, 6)
        _constrain_expr(m, x, a, op, c)
        m &= x == xv
        assert _solve(m).ok == _cmp(a * xv, op, c), (op, a, c, xv)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("a", [1, 2, -1, -3])
def test_univariate_fastpath_matches_bruteforce_shifted_domains(op: str, a: int):
    dom = range(-3, 5)
    for c in (-12, -5, -1, 0, 3, 7, 11):
        for xv in dom:
            m = Model()
            x = m.int("x", -3, 4)
            _constrain_expr(m, x, a, op, c)
            m &= x == xv
            assert _solve(m).ok == _cmp(a * xv, op, c), (op, a, c, xv)


@pytest.mark.parametrize(
    "expr_builder",
    [
        lambda x: (2 * x <= 10),
        lambda x: (3 * x < 8),
        lambda x: (-2 * x >= -1),
        lambda x: (5 * x == 15),
        lambda x: (4 * x != 10),
        lambda x: (-3 * x > -9),
    ],
)
def test_univariate_fastpath_bypasses_pb_and_card(monkeypatch, expr_builder):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called")

    def fail_card(*args, **kwargs):
        raise AssertionError("CardEnc should not be called")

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
    x = m.int("x", 0, 10)
    m &= expr_builder(x)
    r = _solve(m)
    assert r.ok


@pytest.mark.parametrize(
    "expr_builder",
    [
        lambda x: (2 * x <= 10),
        lambda x: (3 * x < 8),
        lambda x: (-2 * x >= -1),
        lambda x: (5 * x == 15),
        lambda x: (4 * x != 10),
        lambda x: (-3 * x > -9),
    ],
)
def test_univariate_fastpath_allocates_no_helper_variables(expr_builder):
    m = Model()
    x = m.int("x", 0, 10)
    top_before = m._top_id()
    hard_before = len(m._hard)
    m &= expr_builder(x)
    assert len(m._hard) >= hard_before
    assert m._top_id() == top_before


@pytest.mark.parametrize(
    "a,op,c",
    [
        (2, "==", 3),  # parity impossible
        (3, "==", 5),  # gcd impossible
        (1, "<", 0),  # x<0 impossible on nonnegative domain
        (-1, ">", 0),  # -x>0 impossible on nonnegative domain
    ],
)
def test_univariate_fastpath_impossible_cases_without_pb(monkeypatch, a: int, op: str, c: int):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    x = m.int("x", 0, 5)
    _constrain_expr(m, x, a, op, c)
    r = _solve(m)
    assert r.status == "unsat"


@pytest.mark.parametrize(
    "a,op,c,xv",
    [
        (2, "<=", 10, 5),
        (2, "<=", 10, 6),
        (-2, ">=", -4, 2),
        (-2, ">=", -4, 3),
        (3, "==", 9, 3),
        (3, "==", 9, 4),
        (-3, ">", -7, 2),
        (-3, ">", -7, 3),
    ],
)
def test_univariate_fastpath_point_witness_cases(a, op, c, xv):
    m = Model()
    x = m.int("x", 0, 8)
    _constrain_expr(m, x, a, op, c)
    m &= x == xv
    r = _solve(m)
    expected = _cmp(a * xv, op, c)
    assert r.ok if expected else r.status == "unsat"


def test_mixed_boolean_expression_uses_budgeted_pb(monkeypatch):
    called = {"pb": 0}

    import hermax.model.compilation.encoders as encoders

    orig = encoders.compile_weighted_sum

    def wrapped(*args, **kwargs):
        called["pb"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(encoders, "compile_weighted_sum", wrapped)

    m = Model()
    x = m.int("x", 0, 6)
    a = m.bool("a")
    b = m.bool("b")
    # One IntVar + two booleans is outside the univariate/big-M fastpath.
    m &= 2 * x + a + b <= 7
    _solve(m)
    assert called["pb"] >= 1


@pytest.mark.parametrize(
    "a,c",
    [
        (2, 3),  # not divisible -> trivially true for all integer x
        (3, 9),  # divisible -> excludes exactly x=3
        (-4, 8),  # divisible with negative scale -> excludes x=-2
    ],
)
def test_univariate_fastpath_not_equal_matches_bruteforce_and_bypasses_pb(
    monkeypatch, a: int, c: int
):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called for univariate '!=' fast path")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    dom = range(-4, 5)
    for xv in dom:
        m = Model()
        x = m.int("x", -4, 4)
        m &= a * x != c
        m &= x == xv
        assert _solve(m).ok == ((a * xv) != c), (a, c, xv)

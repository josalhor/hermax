from __future__ import annotations

import itertools

import pytest

import hermax.model as hm
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
from hermax.model import Model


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
    raise ValueError(op)


def _solve(m: Model):
    return m.solve()


def _constrain_expr(m: Model, x, y, a: int, b: int, op: str, c: int):
    lhs = a * x + b * y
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
    else:
        raise ValueError(op)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize(
    "a,b,c",
    [
        (1, -1, 5),  # offset
        (1, 1, 10),  # additive upper bound
        (2, -1, 0),  # scaled-vs-int
        (3, 2, 17),  # general positive coefficients
        (-2, 3, 4),  # mixed signs
        (-3, -1, -6),  # both negative
    ],
)
def test_unified_bivariate_fastpath_matches_bruteforce_small_domains(
    op: str, a: int, b: int, c: int
):
    dom = range(0, 6)
    for xv, yv in itertools.product(dom, dom):
        m = Model()
        x = m.int("x", 0, 5)
        y = m.int("y", 0, 5)
        _constrain_expr(m, x, y, a, b, op, c)
        m &= x == xv
        m &= y == yv
        assert _solve(m).ok == _cmp(a * xv + b * yv, op, c), (op, a, b, c, xv, yv)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("a,b", [(2, -3), (-2, 3), (3, 1), (-1, -2)])
def test_unified_bivariate_fastpath_matches_bruteforce_shifted_domains(op: str, a: int, b: int):
    xdom = range(-2, 5)
    ydom = range(5, 11)
    for c in (-12, -3, 0, 4, 9, 17):
        for xv, yv in itertools.product(xdom, ydom):
            m = Model()
            x = m.int("x", -2, 4)
            y = m.int("y", 5, 10)
            _constrain_expr(m, x, y, a, b, op, c)
            m &= x == xv
            m &= y == yv
            assert _solve(m).ok == _cmp(a * xv + b * yv, op, c), (op, a, b, c, xv, yv)


@pytest.mark.parametrize(
    "expr_builder",
    [
        lambda x, y: (x + 5 <= y),
        lambda x, y: (x - 3 <= y),
        lambda x, y: (3 * x <= y),
        lambda x, y: (x + 0 <= 2 * y + 1),
        lambda x, y: (2 * x + 3 * y <= 17),
        lambda x, y: (2 * x - 3 * y < 4),
        lambda x, y: (-2 * x + 3 * y >= -1),
        lambda x, y: (3 * x + 2 * y == 11),
    ],
)
def test_unified_bivariate_fastpath_bypasses_pb_and_card_encoders(monkeypatch, expr_builder):
    def fail_card(*args, **kwargs):
        raise AssertionError("CardEnc should not be called for unified bivariate Int fast path")

    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called for unified bivariate Int fast path")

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
    m &= expr_builder(x, y)
    # Add a loose witness to force solving and materialization.
    m &= x >= 0
    r = _solve(m)
    assert r.status in {"sat", "optimum"}


@pytest.mark.parametrize(
    "expr_builder",
    [
        lambda x, y: (x + 5 <= y),
        lambda x, y: (3 * x <= y),
        lambda x, y: (2 * x + 3 * y <= 17),
        lambda x, y: (2 * x + 3 * y == 17),
        lambda x, y: (-2 * x + 3 * y >= -1),
    ],
)
def test_unified_bivariate_fastpath_allocates_no_helper_variables(monkeypatch, expr_builder):
    # Ensure no fallback encoder is used; the check is specifically about helper vars.
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    x = m.int("x", 0, 10)
    y = m.int("y", 0, 10)
    m.compile()
    top_before = m._top_id()
    hard_before = len(m._hard)

    m &= expr_builder(x, y)
    m.compile()

    assert len(m._hard) > hard_before
    assert m._top_id() == top_before


@pytest.mark.parametrize(
    "a,b,op,c",
    [
        (2, 4, "==", 3),  # parity impossible
        (3, 6, "==", 5),  # gcd impossible
        (1, 1, "<", -1),  # impossible over nonnegative domain
        (-1, -1, ">", 0),  # impossible over nonnegative domain
    ],
)
def test_unified_bivariate_fastpath_handles_impossible_cases_without_pb(
    monkeypatch, a: int, b: int, op: str, c: int
):
    def fail_pb(*args, **kwargs):
        raise AssertionError("PBEnc should not be called")

    from hermax.encoder._packed import PBEnc as PackedPBEnc

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    x = m.int("x", 0, 5)
    y = m.int("y", 0, 5)
    _constrain_expr(m, x, y, a, b, op, c)
    r = _solve(m)
    assert r.status == "unsat"


@pytest.mark.parametrize(
    "a,b,op,c,xv,yv",
    [
        (1, 1, "<=", 5, 2, 3),
        (1, 1, "<=", 4, 2, 3),
        (2, -1, ">=", 1, 2, 3),
        (2, -1, ">=", 2, 2, 3),
        (3, 2, "==", 12, 2, 3),
        (3, 2, "==", 13, 2, 3),
        (-2, 3, "<", 4, 1, 2),
        (-2, 3, "<", 3, 1, 2),
    ],
)
def test_unified_bivariate_fastpath_point_witness_cases(a, b, op, c, xv, yv):
    m = Model()
    x = m.int("x", 0, 6)
    y = m.int("y", 0, 6)
    _constrain_expr(m, x, y, a, b, op, c)
    m &= x == xv
    m &= y == yv
    r = _solve(m)
    expected = _cmp(a * xv + b * yv, op, c)
    assert r.ok if expected else r.status == "unsat"


@pytest.mark.parametrize("a,b,c", [(1, 1, 5), (2, 3, 17), (-2, 3, 4), (3, -1, 7)])
def test_unified_bivariate_fastpath_stricts_equivalent_to_shifted_nonstrict(a: int, b: int, c: int):
    dom = range(0, 6)
    for xv, yv in itertools.product(dom, dom):
        m_lt = Model()
        x_lt = m_lt.int("x", 0, 5)
        y_lt = m_lt.int("y", 0, 5)
        _constrain_expr(m_lt, x_lt, y_lt, a, b, "<", c)
        m_lt &= x_lt == xv
        m_lt &= y_lt == yv
        m_le = Model()
        x_le = m_le.int("x", 0, 5)
        y_le = m_le.int("y", 0, 5)
        _constrain_expr(m_le, x_le, y_le, a, b, "<=", c - 1)
        m_le &= x_le == xv
        m_le &= y_le == yv
        assert _solve(m_lt).ok == _solve(m_le).ok, ("<", a, b, c, xv, yv)

        m_gt = Model()
        x_gt = m_gt.int("x", 0, 5)
        y_gt = m_gt.int("y", 0, 5)
        _constrain_expr(m_gt, x_gt, y_gt, a, b, ">", c)
        m_gt &= x_gt == xv
        m_gt &= y_gt == yv
        m_ge = Model()
        x_ge = m_ge.int("x", 0, 5)
        y_ge = m_ge.int("y", 0, 5)
        _constrain_expr(m_ge, x_ge, y_ge, a, b, ">=", c + 1)
        m_ge &= x_ge == xv
        m_ge &= y_ge == yv
        assert _solve(m_gt).ok == _solve(m_ge).ok, (">", a, b, c, xv, yv)


@pytest.mark.parametrize("a,b,c", [(1, 1, 4), (2, -3, 1), (3, 2, 11), (-2, -1, -4)])
def test_unified_bivariate_fastpath_equality_matches_double_inequality(a: int, b: int, c: int):
    dom = range(0, 6)
    for xv, yv in itertools.product(dom, dom):
        m_eq = Model()
        x = m_eq.int("x", 0, 5)
        y = m_eq.int("y", 0, 5)
        _constrain_expr(m_eq, x, y, a, b, "==", c)
        m_eq &= x == xv
        m_eq &= y == yv
        m_dbl = Model()
        x2 = m_dbl.int("x", 0, 5)
        y2 = m_dbl.int("y", 0, 5)
        _constrain_expr(m_dbl, x2, y2, a, b, "<=", c)
        _constrain_expr(m_dbl, x2, y2, a, b, ">=", c)
        m_dbl &= x2 == xv
        m_dbl &= y2 == yv
        assert _solve(m_eq).ok == _solve(m_dbl).ok, (a, b, c, xv, yv)

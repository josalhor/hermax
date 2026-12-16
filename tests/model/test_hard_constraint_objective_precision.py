"""Objective precision must not change the meaning of hard constraints."""

import itertools
import pytest
from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2, 64])
@pytest.mark.parametrize("precision", [None, 2])
@pytest.mark.parametrize("operation", ["product", "mask"])
def test_products_are_independent_of_objective_precision(threshold, precision, operation):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    if precision is not None:
        m.set_objective_precision(decimals=precision)
    if operation == "product":
        x = m.int("x", 0, 8)
        y = m.int("y", 0, 8)
        p = m.product(x, y)
        rows = [(a, b) for a, b in itertools.product(range(9), repeat=2)]
        inputs = lambda a, b: [x == a, y == b]
    else:
        x = m.bool("x")
        y = m.int("y", -2, 3)
        p = m.product(x, y)
        rows = list(itertools.product(range(2), range(-2, 4)))
        inputs = lambda a, b: [x if a else ~x, y == b]
    try:
        for a, b in rows:
            expected = a * b
            result = m.solve(assumptions=[*inputs(a, b), p == expected])
            assert result.ok, (a, b, expected, result.status)
            result = m.solve(assumptions=[*inputs(a, b)])
            assert result.ok and result[p] == expected
            for other in (p.lb, p.ub):
                if other != expected:
                    assert m.solve(assumptions=[*inputs(a, b), p == other]).status == "unsat"
    finally:
        m.close_incremental()


def test_pb_normalizer_rejects_unlowered_integer_terms():
    from hermax.model import PBExpr
    from hermax.model.compilation.encoders import _EncoderDispatch

    m = Model()
    x = m.int("x", 0, 3)
    lifted = PBExpr(m, [], 0, int_terms=[(1, x)])
    with pytest.raises(RuntimeError, match="lowered integer terms"):
        _EncoderDispatch._normalize_pb(lifted, PBExpr.from_item(0))


def test_affine_extraction_rejects_unlowered_integer_terms():
    from hermax.model import PBExpr
    from hermax.model.integer.affine import extract_integer_sum

    m = Model()
    x = m.int("x", 0, 3)
    with pytest.raises(RuntimeError, match="lowered integer terms"):
        extract_integer_sum(m, PBExpr.from_item(x))


@pytest.mark.parametrize("threshold", [None, 2, 5, 64])
@pytest.mark.parametrize("auto_commit", [True, False])
def test_precision_does_not_change_hard_encoding(threshold, auto_commit):
    def build(timing):
        m = Model()
        m.set_integer_binary_threshold(threshold)
        m.set_auto_pb_commit(auto_commit)
        if timing == "early":
            m.set_objective_precision(decimals=2)
        x = m.int("x", -2, 5)
        y = m.int("y", 0, 8)
        z = m.int("z", -2, 8)
        a, b, flag = [m.bool(name) for name in ("a", "b", "flag")]
        pending = [
            x + y == z,
            (3 * x - 2 * y + 4 * a <= 7).only_if(b),
            (x + y != 3),
            (2 * x + y >= 1).iff(flag),
            (x // 2 + y <= 7),
            (a + b <= 1).only_if(flag),
            (m.as_int(a) + m.as_int(~b) == 1).iff(flag),
        ]
        if timing == "late":
            m.set_objective_precision(decimals=2)
        for condition in pending:
            m &= condition
        total = m.sum_var([m.as_int(a), m.as_int(b)])
        m &= total <= 1
        m &= abs(x - y) <= 8
        m &= m.modulo(x, 3) <= 1
        cnf = m.to_cnf()
        prefix = cnf.nv, tuple(map(tuple, cnf.clauses))

        # Nonlinear products may order commutative operands by object identity.
        # Compare their projected semantics, not incidental auxiliary IDs.
        p = m.product(x, y)
        mask = m.product(~a, x)
        m &= p + mask <= 25
        try:
            for xv, yv, av, bv, fv in itertools.product(
                range(-2, 6), range(9), range(2), range(2), range(2)
            ):
                expected = (
                    -2 <= xv + yv <= 8
                    and (not bv or 3 * xv - 2 * yv + 4 * av <= 7)
                    and xv + yv != 3
                    and bool(fv) == (2 * xv + yv >= 1)
                    and xv // 2 + yv <= 7
                    and (not fv or av + bv <= 1)
                    and bool(fv) == (av + 1 - bv == 1)
                    and av + bv <= 1
                    and abs(xv - yv) <= 8
                    and xv % 3 <= 1
                    and xv * yv + (1 - av) * xv <= 25
                )
                result = m.solve(
                    assumptions=[
                        x == xv,
                        y == yv,
                        a if av else ~a,
                        b if bv else ~b,
                        flag if fv else ~flag,
                    ]
                )
                assert result.ok == expected, (timing, xv, yv, av, bv, fv)
                if expected:
                    assert result[p] == xv * yv
                    assert result[mask] == (1 - av) * xv
        finally:
            m.close_incremental()
        return prefix

    assert build("early") == build("late") == build("none")

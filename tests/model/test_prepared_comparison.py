import random

import pytest

from hermax.encoder import PBCompiler
from hermax.model import Model
from hermax.model.compilation.encoders import _EncoderDispatch
from hermax.model.expressions import PBExpr


def _signature(comparison):
    return (
        tuple((lit.id, lit.polarity) for lit in comparison.literals),
        comparison.weights,
        comparison.comparator,
        comparison.bound,
        comparison.reduced,
    )


def test_complement_preserves_raw_and_reduced_bounds():
    rng = random.Random(76017)
    m = Model()
    xs = [m.bool() for _ in range(5)]
    for _ in range(150):
        divisor = rng.randrange(1, 7)
        expr = sum(divisor * rng.randrange(-8, 9) * x for x in xs)
        expr = PBExpr.from_item(expr)
        rhs = PBExpr.from_item(rng.randrange(-40, 41))
        for op, opposite in (("<=", ">"), ("<", ">="), (">=", "<"), (">", "<=")):
            normal = _EncoderDispatch.normalize_comparison(expr, op, rhs)
            expected = _EncoderDispatch.normalize_comparison(expr, opposite, rhs)
            assert _signature(normal.complement()) == _signature(expected)
            assert _signature(normal.complement().complement()) == _signature(normal)


@pytest.mark.parametrize("reified", [False, True])
def test_model_prepares_weighted_sum_once(monkeypatch, reified):
    m = Model()
    xs = [m.bool() for _ in range(5)]
    f = m.bool()
    c = sum(w * x for w, x in zip((8, 2, 2, 5, 1), xs)) <= 2
    original = _EncoderDispatch._normalize_pb
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    def unexpected(*args, **kwargs):
        pytest.fail("A prepared model constraint entered public batch normalization")

    monkeypatch.setattr(_EncoderDispatch, "_normalize_pb", staticmethod(counted))
    monkeypatch.setattr(PBCompiler, "_normalize_item", staticmethod(unexpected))
    m &= c.iff(f) if reified else c
    m.to_cnf()
    assert calls == 1

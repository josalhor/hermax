import itertools
import pytest
from hermax.model import Model
from hermax.model.compilation.domain_frontier import affine_leq_cuts, monotone_leq_cuts
from hermax.model.compilation.semantic_compare import plan_comparison
from hermax.model.expressions import PBExpr


def test_affine_frontier_contract():
    for nx, ny, a, b in itertools.product(range(6), range(6), range(1, 4), range(1, 4)):
        for k in range(-1, a * nx + b * ny + 2):
            expected = list(affine_leq_cuts(nx, a, ny, b, k))
            actual = list(monotone_leq_cuts(nx, lambda x: a * x, ny, lambda y: b * y, k))
            # The only irrelevant difference is the exact negative
            # value of a consequent that is always false.
            assert [(i, max(-1, j)) for i, j in expected] == actual


@pytest.mark.parametrize("op", ["<=", "<", ">=", ">"])
def test_wide_quotient_frontier_does_not_materialize(op):
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y = m.int("x", -5000, 5000), m.int("y", 0, 10000)
    q, r = x // 1000, y // 1000
    lhs = q + r
    before = m._top_id(), len(m._hard), len(m._pending_pb_constraints)
    plan = plan_comparison(m, lhs, op, PBExpr(m, [], 5))
    assert plan is not None
    assert len(plan.rows) <= 12 and len(plan.reverse) <= 12
    assert (m._top_id(), len(m._hard), len(m._pending_pb_constraints)) == before
    assert q._realized is None and r._realized is None


def test_pending_pb_is_normalized_once(monkeypatch):
    from hermax.model.compilation.encoders import _EncoderDispatch

    m = Model()
    xs = [m.bool() for _ in range(4)]
    original = _EncoderDispatch.normalize_comparison
    calls = []

    def tracked(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(_EncoderDispatch, "normalize_comparison", staticmethod(tracked))
    m &= sum(w * x for w, x in zip((2, 3, 5, 7), xs)) <= 6
    assert len(m._pending_pb_constraints) == 1
    assert len(calls) == 1
    m.to_cnf()
    assert len(calls) == 1
    assert not m._pending_pb_constraints


@pytest.mark.parametrize("reified", [False, True])
def test_one_semantic_plan_per_supported_post(monkeypatch, reified):
    from hermax.model import core

    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -4, 9)
    q = x // 2
    original = core.plan_comparison
    calls = []

    def tracked(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(core, "plan_comparison", tracked)
    comparison = 3 * x + 5 * q <= 20
    if reified:
        flag = m.bool()
        m &= comparison.iff(flag)
    else:
        m &= comparison
    m.to_cnf()
    assert len(calls) == 1
    assert q._realized is None


def test_complement_frontier_matches_inverse_search():
    from hermax.model.compilation.domain_frontier import complement_leq_cuts

    # Includes empty/singleton domains, negative values and plateaus.
    for nx, ny in itertools.product(range(1, 5), repeat=2):
        for x in itertools.combinations_with_replacement(range(-1, 3), nx):
            for y in itertools.combinations_with_replacement(range(-1, 3), ny):
                for bound in range(-3, 5):
                    forward = list(
                        monotone_leq_cuts(nx - 1, x.__getitem__, ny - 1, y.__getitem__, bound)
                    )
                    reverse = list(complement_leq_cuts(nx - 1, ny - 1, forward))
                    expected = list(
                        monotone_leq_cuts(
                            nx - 1,
                            lambda i: -x[nx - i - 1],
                            ny - 1,
                            lambda j: -y[ny - j - 1],
                            -bound - 1,
                        )
                    )
                    assert reverse == expected

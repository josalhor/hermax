"""Native regression tests for exact sharing of hard affine reifications."""
from itertools import product

import pytest

from hermax.model import Model
from hermax.model.compilation.presolve import reification_sharing
from hermax.model.compilation.presolve.planner import Facts


def build(threshold):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", -1, 3), m.int("y", -1, 3)
    a, b, c = m.bool("a"), m.bool("b"), m.bool("c")
    m &= (x != y).iff(a)
    m &= (y != x).iff(b)
    m &= (2 * x - 2 * y == 0).iff(~c)
    return m, x, y, a, b, c


@pytest.mark.parametrize("threshold", [None, 2])
def test_shared_reifications_preserve_assumptions_and_objective(threshold):
    m, x, y, a, b, c = build(threshold)
    m.obj += 2 * a + 3 * b + 5 * c
    m.compile()
    assert m._semantic.coverage["affine_reifications_shared"] == 2
    try:
        for i, j, av, bv, cv in product(range(-1, 4), range(-1, 4), (False, True), (False, True), (False, True)):
            result = m.solve(assumptions=[x == i, y == j, a if av else ~a,
                                         b if bv else ~b, c if cv else ~c])
            expected = av == bv == cv == (i != j)
            assert result.ok is expected
            if expected:
                assert result.cost == (10 if av else 0)
                assert [bool(result[v]) for v in (a, b, c)] == [av, bv, cv]
    finally:
        m.close_incremental()


def test_shared_reifications_do_not_grow_encoding(monkeypatch):
    m, *_ = build(None)
    shared = m.to_cnf()
    monkeypatch.setattr(reification_sharing, "plan_reification_sharing", lambda *a, **k: ())
    baseline, *_ = build(None)
    original = baseline.to_cnf()
    assert shared.nv <= original.nv
    assert len(shared.clauses) < len(original.clauses)


def test_half_reification_is_not_a_witness():
    m = Model()
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    a, b = m.bool("a"), m.bool("b")
    m &= (x != y).only_if(a)
    m &= (y != x).iff(b)
    m.compile()
    assert not m._semantic.coverage["affine_reifications_shared"]
    try:
        assert m.solve(assumptions=[x == 0, y == 1, ~a, b]).ok
        assert not m.solve(assumptions=[x == 0, y == 1, a, ~b]).ok
    finally:
        m.close_incremental()


def test_planning_failure_restores_original_reifications(monkeypatch):
    m, x, y, a, b, c = build(None)
    before = tuple(m._semantic.session.pending)
    original = Facts.plan

    def fail(*args, **kwargs):
        raise RuntimeError("planning failure")

    monkeypatch.setattr(Facts, "plan", fail)
    with pytest.raises(RuntimeError, match="planning failure"):
        m.compile()
    after = tuple(m._semantic.session.pending)
    assert len(before) == len(after)
    assert all(e is f and p is q for (e, p), (f, q) in zip(before, after))
    monkeypatch.setattr(Facts, "plan", original)
    m.compile()
    assert m._semantic.coverage["affine_reifications_shared"] == 2
    try:
        assert m.solve(assumptions=[x == 0, y == 1, a, b, c]).ok
        assert not m.solve(assumptions=[x == 0, y == 1, a, b, ~c]).ok
    finally:
        m.close_incremental()


def test_incremental_reification_after_barrier_remains_independent():
    m, x, y, a, b, c = build(None)
    m.compile()
    d = m.bool("d")
    m &= (x != y).iff(d)
    m.compile()
    try:
        assert m.solve(assumptions=[x == 0, y == 1, a, b, c, d]).ok
        assert not m.solve(assumptions=[x == 0, y == 1, a, b, c, ~d]).ok
    finally:
        m.close_incremental()

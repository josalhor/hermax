"""Native regression tests for exact sharing of hard affine reifications."""

from itertools import product

import pytest

from hermax.model import Model
from hermax.model.compilation.presolve import reification_sharing
from hermax.model.compilation.presolve.planner import Facts


def build(threshold):
    m = Model()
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
        for i, j, av, bv, cv in product(
            range(-1, 4), range(-1, 4), (False, True), (False, True), (False, True)
        ):
            result = m.solve(
                assumptions=[x == i, y == j, a if av else ~a, b if bv else ~b, c if cv else ~c]
            )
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


def _guard_family(threshold, complement):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    a = m.bool("a")
    b = ~a if complement else m.bool("b")
    xs = list(m.int_vector("x", 8, 0, 9))
    ys = list(m.int_vector("y", 8, 0, 9))
    for k, (x, y) in enumerate(zip(xs, ys)):
        offset = k % 3 - 1
        m &= (x - y == offset).only_if(a)
        m &= (y - x == -offset).only_if(b)
    return m, a, b, xs, ys


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("complement", [False, True])
def test_guard_family_factor_preserves_original_propagation(monkeypatch, threshold, complement):
    from pysat.solvers import Solver
    from hermax.model.compilation.presolve.compiler import SemanticCompiler

    def compile_case():
        m, a, b, xs, ys = _guard_family(threshold, complement)
        probes = [a, b, xs[0] >= 3, ys[0] >= 4, xs[1] >= 5, ys[1] >= 6, xs[-1] >= 5, ys[-1] >= 4]
        dims = [m._lit_to_dimacs(p) for p in probes]
        # Probe each equality in each guard combination, including a false
        # branch that must leave the corresponding arithmetic unconstrained.
        values = [
            [tuple(m._lit_to_dimacs(p) for p in x._exact_value_atoms(i)) for i in range(10)]
            for x in (xs[0], ys[0])
        ]
        return m, m.to_cnf(), dims, values

    m, new, nd, values = compile_case()
    assert m._semantic.coverage["guarded_equalities_factored"] == 8
    monkeypatch.setattr(
        SemanticCompiler,
        "_factor_guarded_equalities",
        lambda self, m, plan, payloads, bindings: payloads,
    )
    _, old, od, _ = compile_case()
    assert len(new.clauses) < len(old.clauses)
    assert sum(map(len, new.clauses)) < sum(map(len, old.clauses))
    assert max(map(len, new.clauses)) <= max(map(len, old.clauses))
    assert new.nv <= old.nv + int(not complement)
    with Solver(bootstrap_with=old.clauses) as before, Solver(bootstrap_with=new.clauses) as after:
        for partial in product((-1, 0, 1), repeat=len(nd)):
            ok, implied = before.propagate(assumptions=[p * v for p, v in zip(od, partial) if v])
            valid, forced = after.propagate(assumptions=[p * v for p, v in zip(nd, partial) if v])
            if not ok:
                assert not valid
            elif valid:
                for p, q in zip(od, nd):
                    if p in implied:
                        assert q in forced
                    if -p in implied:
                        assert -q in forced
        for av, bv, x, y in product((False, True), (False, True), range(10), range(10)):
            assumptions = [
                nd[0] if av else -nd[0],
                nd[1] if bv else -nd[1],
                *values[0][x],
                *values[1][y],
            ]
            expected = (not complement or av != bv) and (not (av or bv) or x - y == -1)
            assert after.solve(assumptions=assumptions) == expected


def test_guard_family_planning_failure_does_not_publish_definitions(monkeypatch):
    m, *_ = _guard_family(None, False)
    pending = tuple(m._semantic.session.pending)
    keys = set(m._definitions.canonical)
    with monkeypatch.context() as patch:

        def fail(*args, **kwargs):
            raise RuntimeError("planning failure")

        patch.setattr(Facts, "plan", fail)
        with pytest.raises(RuntimeError, match="planning failure"):
            m.compile()
    assert set(m._definitions.canonical) == keys
    assert all(e is f and p is q for (e, p), (f, q) in zip(pending, m._semantic.session.pending))
    m.compile()
    assert m._semantic.coverage["guarded_equalities_factored"] == 8

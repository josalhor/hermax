from itertools import product

import pytest

from hermax.encoder._packed import _ModelPBCompiler as PBCompiler
from hermax.model import Model, Clause, ClauseGroup
from hermax.model.compilation.compiled_constraint import CompiledConstraint
from hermax.model.compilation.encoders import _NormalizedComparison


def test_failed_deferred_pb_commit_preserves_pending_constraint(monkeypatch):
    model = Model()
    a = model.bool("a")
    b = model.bool("b")
    model &= a + b <= 1
    before_pending = list(model._pending_pb_constraints)
    before_hard = list(model._hard)

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic encoder failure")

    monkeypatch.setattr(PBCompiler, "_compile_prepared", staticmethod(fail))
    with pytest.raises(RuntimeError, match="synthetic encoder failure"):
        model._commit_pb()

    assert model._pending_pb_constraints == before_pending
    assert model._hard == before_hard
    assert not model._semantic.session.poisoned


def test_late_deferred_pb_failure_does_not_leave_partial_hard_formula(monkeypatch):
    model = Model()
    a, b, c, d = (model.bool(name) for name in "abcd")
    model &= a + b <= 1
    model &= c + d <= 1
    before_pending = list(model._pending_pb_constraints)

    original = PBCompiler._compile_prepared
    calls = 0

    def fail_on_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic late encoder failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(PBCompiler, "_compile_prepared", staticmethod(fail_on_second))
    with pytest.raises(RuntimeError, match="synthetic late encoder failure"):
        model._commit_pb()

    assert model._pending_pb_constraints == before_pending
    assert model._hard == []
    assert not model._semantic.session.poisoned


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("failure", ["prepare", "compile", "convert", "materialize"])
def test_retry_after_deferred_pb_failure_preserves_constraints(monkeypatch, batch, failure):
    model = Model()
    model.set_merge_pb_optimization(batch)
    color = model.enum("color", ["red", "blue"])
    red, blue = color == "red", color == "blue"
    a, b, c, d = (model.bool(name) for name in "abcd")
    model &= red + a <= 1
    weighted = 2 * b + 3 * c + 4 * d <= 5
    model &= weighted.only_if(color == "red") if failure == "materialize" else weighted

    if failure == "prepare":
        owner, method = _NormalizedComparison, "for_batch"
    elif failure == "materialize":
        owner, method = CompiledConstraint, "materialize"
    elif failure == "compile":
        owner, method = PBCompiler, "_compile_prepared"
    else:
        owner, method = Model, "_cnfplus_to_clausegroup"
    original = getattr(owner, method)
    calls = 0

    def fail_on_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic deferred compilation failure")
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        replacement = staticmethod(fail_on_second) if failure == "compile" else fail_on_second
        patch.setattr(owner, method, replacement)
        with pytest.raises(RuntimeError, match="synthetic deferred compilation failure"):
            model.solve()

    assert model.solve(assumptions=[~red, ~blue]).status == "unsat"
    assert model.solve(assumptions=[red, a]).status == "unsat"
    weighted_assumptions = [red, b, c, d] if failure == "materialize" else [b, c, d]
    assert model.solve(assumptions=weighted_assumptions).status == "unsat"
    assert model.solve(assumptions=[red, ~blue]).status == "sat"


def test_posted_pb_constraint_snapshots_both_operands():
    m = Model()
    a, b, c = m.bool("a"), m.bool("b"), m.bool("c")
    lhs, rhs = a + b, c + 1
    m &= lhs <= rhs
    lhs.add(1, inplace=True)
    rhs.add(-1, inplace=True)
    m &= a
    m &= ~b
    m &= ~c
    assert m.solve().status == "sat"


@pytest.mark.parametrize("materialize", [False, True])
def test_conjunction_captures_clause_before_inplace_mutation(materialize):
    m = Model()
    xs = m.int_vector("x", 2, 0, 1)
    a, b, c = (m.bool() for _ in range(3))
    clause = a | b
    derived = clause & xs.all_different()
    if materialize:
        tuple(derived.iter_enforcement_dimacs())
    clause.append(c, inplace=True)
    m &= derived
    assert m.solve(assumptions=[~a, ~b, c]).status == "unsat"


def test_clause_literal_accessor_cannot_modify_implication():
    m = Model()
    a, b, c = (m.bool() for _ in range(3))
    clause = a | b
    clause.literals.clear()
    m &= clause.implies(c)
    assert m.solve(assumptions=[a, ~b, ~c]).status == "unsat"


def test_guarded_pb_reuses_original_snapshot_with_independent_compilation():
    model = Model()
    a, b, guard = (model.bool(name) for name in ("a", "b", "guard"))
    expression = 2 * a + b
    base = expression <= 1
    guarded = base.only_if(guard)
    expression.add(-2, inplace=True)

    base.clauses()
    assert guarded._compiled is None
    model &= guarded
    assert model.solve(assumptions=[a, guard]).status == "unsat"
    assert model.solve(assumptions=[a, ~guard]).ok


@pytest.mark.parametrize("preprocessing", [False, True])
@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("kind", ["implies", "negated_guard", "negated_implies", "negated_iff"])
def test_reified_snapshots_survive_original_extension(preprocessing, threshold, kind):
    m = Model()
    m.set_preprocessing(preprocessing)
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 2)
    g, h = m.bool("g"), m.bool("h")
    source = m.table([x], allowed=[(1,)])
    if kind == "implies":
        derived = source.implies(g)
        expected = lambda a, b: a != 1 or b
    elif kind == "negated_guard":
        derived = ~source.only_if(g)
        expected = lambda a, b: b and a != 1
    elif kind == "negated_implies":
        derived = ~source.implies(g)
        expected = lambda a, b: a == 1 and not b
    else:
        source = ClauseGroup(m, [Clause(m, [x == 1])])
        derived = ~source.iff(g)
        expected = lambda a, b: (a == 1) != b
    m &= derived
    source.extend(h, inplace=True)
    try:
        for a, b, c in product(range(3), (False, True), (False, True)):
            r = m.solve(assumptions=[x == a, g if b else ~g, h if c else ~h])
            assert r.ok == expected(a, b)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_concrete_group_can_explicitly_extend_with_deferred_native_constraint(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 2)
    g = m.bool("g")
    group = ClauseGroup(m, [Clause(m, [g])])
    group.extend(m.table([x], allowed=[(1,)]), inplace=True)
    assert m._compilation_depth == 0
    m &= group
    try:
        assert m.solve(assumptions=[x == 1, g]).ok
        assert not m.solve(assumptions=[x == 0, g]).ok
        assert not m.solve(assumptions=[x == 1, ~g]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("inspect_first", [False, True])
def test_extension_preserves_nested_deferred_rows(threshold, inspect_first):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 2)
    g, h = m.bool("g"), m.bool("h")
    group = (m.table([x], allowed=[(1,)]) & h).only_if(g)
    if inspect_first:
        tuple(group.iter_enforcement_dimacs())
    group.extend(h, inplace=True)
    m &= group
    try:
        assert m.solve(assumptions=[x == 0, ~g, h]).ok
        assert m.solve(assumptions=[x == 1, g, h]).ok
        assert not m.solve(assumptions=[x == 0, g, h]).ok
        assert not m.solve(assumptions=[x == 1, g, ~h]).ok
    finally:
        m.close_incremental()

import pytest

from hermax.encoder._packed import _ModelPBCompiler as PBCompiler
from hermax.model import Model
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

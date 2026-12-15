"""Core modeling semantics for expressions, constraints, and integer domains."""

import pytest

from hermax.model import Model, ClauseGroup, PBExpr, PBConstraint


# =====================================================================
# SECTION I: COMPARATORS FINALIZE TO LAZY PBConstraint DESCRIPTORS
# =====================================================================


def test_pb_comparator_finalizes_to_pbconstraint_descriptor():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")

    expr = a + b
    assert isinstance(expr, PBExpr)  # expression stage still exists

    # Finalization stage: comparisons produce addable PBConstraint descriptors.
    for out in [expr <= 1, expr < 2, expr >= 1, expr > 0, expr == 1]:
        assert isinstance(out, PBConstraint)
        assert isinstance(out.clauses(), ClauseGroup)


def test_pbexpr_vs_pbexpr_comparisons_are_supported_and_lazy():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")
    c = model.bool("c")
    d = model.bool("d")

    lhs = 2 * a + b
    rhs = c + d

    # RHS shifting / normalization is implementation detail.
    # Public semantics: valid and returns PBConstraint descriptor.
    for out in [lhs <= rhs, lhs >= rhs, lhs == rhs]:
        assert isinstance(out, PBConstraint)
        assert isinstance(out.clauses(), ClauseGroup)


def test_pbexpr_comparators_remain_cross_model_safe():
    model_a = Model()
    model_b = Model()

    x = model_a.bool("x")
    y = model_b.bool("y")

    with pytest.raises(ValueError, match="different models"):
        _ = (x + 1 * x) <= (y + 1 * y)


def test_pbexpr_offsets_are_allowed_and_normalize_semantically():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")

    # Offsets are now supported as part of the public algebraic PBExpr DSL.
    expr = a + b + 0 - 0
    assert isinstance(expr, PBExpr)

    expr2 = a + b + 1
    expr3 = 1 + a + b
    assert isinstance(expr2, PBExpr)
    assert isinstance(expr3, PBExpr)

    # Equivalent forms should both encode the same semantics.
    m1 = Model()
    x1 = m1.bool("x1")
    y1 = m1.bool("y1")
    m1 &= x1 + y1 + 2 <= 3
    r1 = m1.solve()
    assert r1.ok
    # x1+y1 <= 1
    assert int(r1[x1]) + int(r1[y1]) <= 1

    m2 = Model()
    x2 = m2.bool("x2")
    y2 = m2.bool("y2")
    m2 &= x2 + y2 <= 1
    r2 = m2.solve()
    assert r2.ok
    assert int(r2[x2]) + int(r2[y2]) <= 1


# =====================================================================
# SECTION II: CLAUSEGROUP IS A REAL IMMUTABLE TYPE (NOT JUST A LIST)
# =====================================================================


def test_clausegroup_is_its_own_type_and_exposes_clauses():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")

    pb = a + b <= 1
    assert isinstance(pb, PBConstraint)
    cg = pb.clauses()
    assert isinstance(cg, ClauseGroup)
    assert hasattr(cg, "_clauses")
    assert len(cg) == len(cg._clauses)
    assert tuple(cg.iter_enforcement_dimacs()) == tuple(cg._clauses)


def test_clausegroup_rejects_disjunction_operator():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")
    c = model.bool("c")

    cg = (a + b <= 1).clauses()

    with pytest.raises((TypeError, AttributeError)):
        cg |= c


def test_pbconstraint_only_if_and_implies_literal_are_supported_and_chainable():
    model = Model()
    a = model.bool("a")
    b = model.bool("b")
    c = model.bool("c")
    d = model.bool("d")

    pb = a + b <= 1
    assert isinstance(pb.only_if(c), PBConstraint)
    out = pb.implies(d)
    assert isinstance(out, (PBConstraint, ClauseGroup))


# =====================================================================
# SECTION III: INCLUSIVE INTEGER DOMAINS
# =====================================================================


def test_int_domain_includes_both_bounds():
    model = Model()
    speed = model.int("speed", lb=0, ub=4)
    for value in range(5):
        result = model.solve(assumptions=[speed == value])
        assert result.ok and result[speed] == value


def test_int_unary_width_matches_inclusive_upper_bound_span():
    model = Model()
    speed = model.int("speed", lb=0, ub=4)  # 5 representable values under [lb, ub]
    a = model.bool("a")

    expr = a + speed
    assert isinstance(expr, PBExpr)
    assert len(expr.terms) == 1
    assert expr.int_terms == [(1, speed)]
    assert len(expr._realize_int_terms(model).terms) == 1 + (4 - 0)

    scaled = 3 * speed
    assert isinstance(scaled, PBExpr)
    assert scaled.int_terms == [(3, speed)]
    scaled = scaled._realize_int_terms(model)
    assert len(scaled.terms) == (4 - 0)
    assert all(term.coefficient == 3 for term in scaled.terms)


def test_int_accepts_fixed_domain_and_rejects_inverted_domain():
    model = Model()
    fixed = model.int("x", lb=5, ub=5)
    result = model.solve()
    assert result.ok and result[fixed] == 5

    with pytest.raises(ValueError):
        model.int("y", lb=6, ub=5)


def test_static_arithmetic_is_opt_in_and_preserves_incremental_compile():
    baseline = Model()
    baseline.set_integer_binary_threshold(None)
    x = baseline.int("x", 0, 5)
    y = baseline.int("y", 0, 5)
    baseline &= x + 1 <= y
    baseline.compile()
    baseline_clauses = len(baseline.to_cnf().clauses)

    adapted = Model()
    adapted.set_integer_binary_threshold(None)
    adapted.set_static_arithmetic(
        extended=True,
        simplify_suffix=True,
        eager=False,
    )
    ax = adapted.int("x", 0, 5)
    ay = adapted.int("y", 0, 5)
    adapted &= ax + 1 <= ay
    adapted.compile()
    compiled = adapted.to_cnf()
    assert len(compiled.clauses) <= baseline_clauses
    adapted.compile()
    assert len(adapted.to_cnf().clauses) == len(compiled.clauses)


def test_v4_guarded_affine_partitions_are_opt_in_and_bounded():
    model = Model()
    model.set_integer_binary_threshold(None)
    model.set_static_arithmetic(extended=True, v4=True)
    x = model.int("x", 1, 5)
    y = model.int("y", -5, 5)
    guards = [model.bool(f"g{i}") for i in range(3)]

    model &= sum(guards) == 1
    model &= (2 * y == 2 * x).only_if(guards[0])
    model &= (y == -x).only_if(guards[1])
    model &= (y + 1 == x).only_if(guards[2])
    model &= x + y == 0
    model.compile()

    assert model._semantic.last["v4_intake_work"] > 0
    assert model._semantic.last["v4_partition_blocks"] > 0
    assert len(model._semantic.v4_guarded_rows) == 3
    result = model.solve()
    assert result.ok and result[guards[1]]


@pytest.mark.parametrize("value", [-1, 5])
def test_int_out_of_domain_exact_equality_is_a_lazy_contradiction(value):
    model = Model()
    speed = model.int("speed", lb=0, ub=4)
    before = model._top_id(), len(model._hard)
    condition = speed == value
    assert (model._top_id(), len(model._hard)) == before
    assert isinstance(condition, ClauseGroup)
    model &= condition
    assert model.solve().status == "unsat"


# =====================================================================
# SECTION IV: DEFERRED/TODO AREAS (ENCODING SHAPE NOT FIXED YET)
# =====================================================================


def test_enum_equality_between_two_enums_is_clausegroup_todo_shape():
    model = Model()
    color1 = model.enum("color1", choices=["red", "green", "blue"])
    color2 = model.enum("color2", choices=["red", "green", "blue"])

    eq = color1 == color2
    assert isinstance(eq, ClauseGroup)
    # Exact clause shape intentionally unspecified for now.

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
    with model.physical_inspection():
        assert len(expr._realize_int_terms(model).terms) == 1 + (4 - 0)

    scaled = 3 * speed
    assert isinstance(scaled, PBExpr)
    assert scaled.int_terms == [(3, speed)]
    with model.physical_inspection():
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


def test_single_compiler_lazy_schedule_preserves_incremental_compile():
    baseline = Model()
    baseline.set_integer_binary_threshold(None)
    baseline.set_eager_compilation(True)
    x = baseline.int("x", 0, 5)
    y = baseline.int("y", 0, 5)
    baseline &= x + 1 <= y
    baseline.compile()
    baseline_clauses = len(baseline.to_cnf().clauses)

    adapted = Model()
    adapted.set_integer_binary_threshold(None)
    assert not hasattr(adapted, "set_static_arithmetic")
    ax = adapted.int("x", 0, 5)
    ay = adapted.int("y", 0, 5)
    adapted &= ax + 1 <= ay
    adapted.compile()
    compiled = adapted.to_cnf()
    assert len(compiled.clauses) <= baseline_clauses
    adapted.compile()
    assert len(adapted.to_cnf().clauses) == len(compiled.clauses)


def test_guarded_rows_affine_partitions_are_enabled_and_bounded():
    model = Model()
    model.set_integer_binary_threshold(None)
    x = model.int("x", 1, 5)
    y = model.int("y", -5, 5)
    guards = [model.bool(f"g{i}") for i in range(3)]

    model &= sum(guards) == 1
    model &= (2 * y == 2 * x).only_if(guards[0])
    model &= (y == -x).only_if(guards[1])
    model &= (y + 1 == x).only_if(guards[2])
    model &= x + y == 0
    model.compile()

    assert model._semantic.last["analysis_intake_work"] > 0
    assert model._semantic.last["analysis_partition_blocks"] > 0
    assert len(model._semantic.session.facts.guarded.rows) == 3
    result = model.solve()
    assert result.ok and result[guards[1]]


def test_guarded_affine_progression_compacts_downstream_integer():
    model = Model()
    model.set_integer_binary_threshold(None)
    x, w, p = (model.int(name, 0, 10) for name in ("x", "w", "p"))
    y, z = (model.int(name, 0, 22) for name in ("y", "z"))
    b, c, g = (model.bool(name) for name in ("b", "c", "g"))

    model &= (y == 2 * x).only_if(~b)
    model &= (y == 2 * x + 2).only_if(b)
    model &= (z == 2 * w).only_if(~c)
    model &= (z == 2 * w + 2).only_if(c)
    model &= (y == z).only_if(~g)
    model &= (y == z + 1).only_if(g)
    model &= (p == 0).only_if(~g)
    model &= (p == x).only_if(g)
    model.compile()

    # Parity rules out g, so p needs no physical integer span.
    facts = model._semantic.session.facts
    d = facts.domains[model._semantic.owners[("bool", g.id)]]
    assert d.lo == d.hi == 0
    assert model._semantic.last["compact_span_removed"] >= 10
    cnf = model.to_cnf()
    assert cnf.nv <= 68
    assert len(cnf.clauses) <= 235
    result = model.solve()
    assert result.ok and result[p] == 0
    assert model.solve(assumptions=[p > 0]).status == "unsat"
    assert model.solve(assumptions=[g]).status == "unsat"


def test_rational_affine_partitions_compact_downstream_integer():
    model = Model()
    model.set_integer_binary_threshold(None)
    x, y, z = (model.int(name, 0, 30) for name in ("x", "y", "z"))
    w, p = (model.int(name, 0, 10) for name in ("w", "p"))
    b, c, g = (model.bool(name) for name in ("b", "c", "g"))

    model &= (2 * x == 3 * y).only_if(~b)
    model &= (2 * x == 3 * y + 6).only_if(b)
    model &= (z == 3 * w).only_if(~c)
    model &= (z == 3 * w + 3).only_if(c)
    model &= (x == z).only_if(~g)
    model &= (x == z + 1).only_if(g)
    model &= (p == 0).only_if(~g)
    model &= (p == w).only_if(g)
    model.compile()

    # Each branch of the rational affine relation proves x == 0 mod 3.
    # Since z also has that residue, g is false and p has no physical span.
    facts = model._semantic.session.facts
    d = facts.domains[model._semantic.owners[("bool", g.id)]]
    assert d.lo == d.hi == 0
    assert model._semantic.last["compact_span_removed"] >= 10
    cnf = model.to_cnf()
    assert cnf.nv <= 94
    assert len(cnf.clauses) <= 327
    result = model.solve()
    assert result.ok and result[p] == 0
    assert model.solve(assumptions=[p > 0]).status == "unsat"
    assert model.solve(assumptions=[g]).status == "unsat"
    # Both original rational branches still have feasible assignments.
    assert model.solve(assumptions=[b]).ok
    assert model.solve(assumptions=[~b]).ok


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


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("eager", [False, True])
def test_broken_weights_guard_intake(threshold, eager):
    model = Model()
    model.set_integer_binary_threshold(threshold)
    model.set_eager_compilation(eager)
    x = model.int("weight", 1, 5)
    y = model.int("contribution", -5, 5)
    guards = model.bool_vector("pan", 3)
    model &= guards.exactly_one()
    # These are the three native descriptor shapes used in Rosetta.
    model &= (y == x).only_if(guards[0])
    model &= (y + x == 0).only_if(guards[1])
    model &= (y == 0).only_if(guards[2])
    if not eager:
        assert not model._semantic.session.facts.guarded.rows
    model &= x + y == 0
    model.compile()
    facts = model._semantic.session.facts
    assert len(facts.guarded.rows) == 3
    assert model._semantic.last.get("analysis_partition_blocks", 0) > 0
    for i, guard in enumerate(guards):
        atom = model._semantic.owners[("bool", guard.id)]
        assert facts.domains[atom].lo == facts.domains[atom].hi == int(i == 1)
    result = model.solve()
    assert result.ok and result[guards[1]]
    assert model.solve(assumptions=[guards[0]]).status == "unsat"
    assert model.solve(assumptions=[guards[2]]).status == "unsat"


def test_guarded_clause_is_snapshotted_on_post():
    model = Model()
    x = model.int("x", -2, 2)
    g = model.bool("g")
    extra = model.bool("extra")
    c = (x == 0).only_if(g)
    model &= c
    c.append(extra, inplace=True)
    model &= g
    model &= extra
    model.compile()
    assert model.solve(assumptions=[x == 1]).status == "unsat"


def test_eager_compilation_option_flushes_existing_batch():
    model = Model()
    x = model.int("x", 0, 5)
    y = model.int("y", 0, 5)
    model &= x + y == 4
    session = model._semantic.session
    assert len(session.pending) == 1
    model.set_eager_compilation(True)
    assert not session.pending
    model &= x - y == 0
    assert not session.pending
    model.set_eager_compilation(False)
    model &= x <= y
    assert len(session.pending) == 1
    model.compile()
    assert not session.pending
    assert model.solve().ok


@pytest.mark.parametrize("threshold", [None, 2])
def test_native_integer_comparisons_share_affine_intake(threshold):
    model = Model()
    model.set_integer_binary_threshold(threshold)
    x = model.int("x", 0, 5)
    y = model.int("y", 0, 5)
    before = model._top_id(), len(model._hard)
    direct = x == y
    affine = x - y == 0
    assert (model._top_id(), len(model._hard)) == before
    model &= direct
    model &= affine
    entries = model._semantic.session.pending
    assert len(entries) == 2
    assert entries[0][0].row == entries[1][0].row
    assert entries[0][0].hard and entries[1][0].hard
    model.compile()
    assert model.solve(assumptions=[x == 1, y == 2]).status == "unsat"


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("direct", [False, True])
def test_affine_reification_is_a_single_symbolic_posting(threshold, direct):
    model = Model()
    model.set_integer_binary_threshold(threshold)
    x = model.int("x", 0, 2)
    y = model.int("y", 0, 2)
    flag = model.bool("flag")
    before = model._top_id(), len(model._hard)
    relation = x == y if direct else x - y == 0
    constraint = relation.iff(flag)
    assert (model._top_id(), len(model._hard)) == before
    model &= constraint
    entries = model._semantic.session.pending
    assert len(entries) == 2
    assert all(not e.hard for e, _ in entries)
    assert entries[0][0].guard is not None
    assert entries[1][0].guard is None  # disequality remains opaque
    model.compile()
    for a, b, g in [(0, 0, True), (0, 1, False), (1, 1, False), (1, 2, True)]:
        result = model.solve(assumptions=[x == a, y == b, flag if g else ~flag])
        assert result.ok == ((a == b) == g)


def test_scoped_posting_snapshots_signed_guards():
    model = Model()
    x = model.int("x", 0, 2)
    y = model.int("y", 0, 2)
    g = model.bool("g")
    from hermax.model.expressions import Literal

    # A caller-owned literal wrapper must not change a queued implication.
    alias = Literal(model, g.id, g.name, True)
    model &= (x == y).only_if(alias)
    alias.polarity = False
    model &= g
    model.compile()
    assert model.solve(assumptions=[x == 0, y == 1]).status == "unsat"


def test_mixed_guarded_assignment_activity_compacts_downstream_integer():
    for threshold in (None, 2):
        m = Model()
        m.set_integer_binary_threshold(threshold)
        x, y = (m.int(n, 0, 11) for n in ("x", "y"))
        a, b, c = (m.int(n, 0, 3) for n in ("a", "b", "c"))
        p, q = m.int("p", 0, 100), m.int("q", 99, 100)
        g = m.bool()
        m &= (x + y == 10).only_if(~g)
        m &= (x + y == 11).only_if(g)
        m &= (p == 0).only_if(~g)
        m &= (p == q).only_if(g)
        m &= m.vector([a, b, c]).all_different()
        m &= x + y + a + b + c == 17
        m.compile()
        facts = m._semantic.session.facts
        guard = facts.domains[m._semantic.owners["bool", g.id]]
        domain = facts.domains[m._semantic.owners["int", id(p)]]
        assert guard.lo == guard.hi == 1
        assert (domain.lo, domain.hi) == (99, 100)
        cnf = m.to_cnf()
        assert cnf.nv <= (59 if threshold is None else 99)
        assert len(cnf.clauses) <= (393 if threshold is None else 230)
        try:
            assert not m.solve(assumptions=[~g]).ok
            for value in (99, 100):
                r = m.solve(assumptions=[p == value])
                assert r.ok and r[p] == r[q] == value
                assert r[x] + r[y] == 11
                assert {r[a], r[b], r[c]} == {1, 2, 3}
            assert not m.solve(assumptions=[p == 98]).ok
        finally:
            m.close_incremental()

from hermax.model import Model
from hermax.model.integer.affine import analyze_affine_side
from hermax.model.compilation.encoders import _EncoderDispatch
from hermax.model.expressions import PBExpr, Term


def test_boolean_count_projection_retains_raw_occurrences():
    m = Model()
    a, b = m.bool(), m.bool()
    expr = PBExpr._from_terms_trusted(m, [Term(1, a), Term(1, a), Term(1, ~b)], 3, collapsed=False)
    side = analyze_affine_side(m, expr)
    count, offset = side.count
    assert [m._lit_to_dimacs(lit) for lit in count] == [a.id, a.id, -b.id]
    assert offset == 3
    assert side.pure() is None
    assert side.singleton is None
    _, booleans, _ = side.parts(allow_booleans=True)
    assert [(m._lit_to_dimacs(lit), c) for lit, c in booleans] == [(a.id, 2), (-b.id, 1)]


def test_singleton_and_unit_projection_are_not_interchangeable():
    m = Model()
    a, b = m.bool(), m.bool()
    expr = PBExpr._from_terms_trusted(m, [Term(4, a), Term(0, b)], 5)
    side = analyze_affine_side(m, expr)
    assert side.count is None
    lit, coefficient, constant = side.singleton
    assert lit.id == a.id
    assert (coefficient, constant) == (4, 5)


def test_partial_threshold_does_not_become_independent_boolean():
    m = Model()
    x = m.int("x", -2, 4)
    m.compile()
    side = analyze_affine_side(m, PBExpr.from_item(x >= 1))
    assert side.pure() is None
    assert side.count is None
    assert side.singleton is None
    assert side.parts(allow_booleans=True) is None


def test_full_semantic_owner_and_offset_are_preserved():
    m = Model()
    m.set_strict_compilation(True)
    x = m.int("x", -2, 4)
    a = m.bool()
    before = m._top_id(), len(m._hard)
    side = analyze_affine_side(m, 3 * x + 2 * a + 5)
    assert x._encoding_pending
    assert (m._top_id(), len(m._hard)) == before
    assert side.pure() is None
    ints, booleans, offset = side.parts(allow_booleans=True)
    assert ints[0][0] is x and ints[0][1] == 3
    assert booleans[0][0].id == a.id and booleans[0][1] == 2
    assert offset == 5


def test_addition_domain_cuts_do_not_reconstruct_pb_expression(monkeypatch):
    m = Model()
    x, y, z = [m.int(n, 0, upper) for n, upper in (("x", 8), ("y", 8), ("z", 3))]

    def unexpected(*args, **kwargs):
        raise AssertionError("Domain cuts already know their operands")

    monkeypatch.setattr(PBExpr, "_realize_int_terms", unexpected)
    rows = _EncoderDispatch._addition_domain_cuts(m, x, y, z, 0, equality=True)
    assert rows


def test_weighted_equality_queries_only_relevant_eo_groups(monkeypatch):
    m = Model()
    x = m.int("x", 0, 9)
    a, b, c = [m.bool() for _ in range(3)]
    m &= a + b == 1
    for _ in range(30):
        u, v = m.bool(), m.bool()
        m &= u + v == 1

    class NoFullScan(dict):
        def values(self):
            raise AssertionError("Weighted equality should project the indexed EO groups")

    m._structure_facts.eo.groups = NoFullScan(m._structure_facts.eo.groups)
    m &= x == 2 * a + 3 * b + 4 * c
    assert m.to_cnf().clauses


def test_affine_analysis_does_not_materialize_nonlinear_operand():
    m = Model()
    m.set_strict_compilation(True)
    x, y = m.int("x", -2, 4), m.int("y", 0, 4)
    p = m.product(x, y)
    before = m._top_id(), len(m._hard)
    side = analyze_affine_side(m, 3 * p + x)
    assert side.parts(allow_booleans=True) is None
    assert not p._ready and x._encoding_pending and y._encoding_pending
    assert (m._top_id(), len(m._hard)) == before

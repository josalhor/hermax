"""Shared finite-domain facts must reduce encodings without losing models."""

from itertools import product

import pytest
from hermax.model import Model, sum_expr


def test_pending_weighted_permutation_compiles_to_constants():
    m = Model()
    x = m.int_vector("x", 10, 0, 9)
    coeffs = (223000, 25001, 2342, 12049, -698690, 101000, 10610, 111, 1011032, -89790)
    expected = (4, 5, 2, 0, 3, 6, 8, 9, 1, 7)
    m &= x.all_different()
    m &= sum(c * v for c, v in zip(coeffs, x)) == 0
    m.compile()
    cnf = m.to_cnf()
    assert cnf.nv <= 1
    assert len(cnf.clauses) <= 2
    r = m.solve()
    assert r.ok and tuple(r[v] for v in x) == expected
    assert m.solve(assumptions=[x[0] == 3]).status == "unsat"
    assert m.solve(assumptions=[x[0] == 4]).ok


@pytest.mark.parametrize("conditional", [False, True])
def test_pending_distinct_is_not_a_global_fact_under_a_guard(conditional):
    m = Model()
    a, b = m.int("a", 0, 2), m.int("b", 0, 2)
    g = m.bool("g")
    constraint = m.vector([a, b]).all_different()
    m &= constraint.only_if(g) if conditional else constraint
    m &= a == 1
    m.compile()
    for i, j in product(range(3), repeat=2):
        for on in (False, True):
            r = m.solve(assumptions=[a == i, b == j, g if on else ~g])
            assert r.ok == (i == 1 and (i != j or (conditional and not on)))


@pytest.mark.parametrize("signed", [False, True])
def test_sparse_function_rewrite_preserves_every_supported_pair(signed):
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y = m.int("x", 1, 49), m.int("y", 1, 49)

    def square(v):
        return v.piecewise(base_value=1, steps={t: t * t for t in range(2, 50)})

    fx = 49**2 - sum_expr((2 * t - 1) * ~(x >= t) for t in range(2, 50)) if signed else square(x)
    m &= fx == square(y) + 192
    # Public predicate identities must survive the cofactor.
    probe = x >= 23
    m.compile()
    assert m._semantic.coverage["sparse_function_terms_removed"] > 0
    cnf = m.to_cnf()
    assert len(cnf.clauses) < 2000
    for a, b in product(range(1, 50), repeat=2):
        expected = a * a == b * b + 192
        r = m.solve(assumptions=[x == a, y == b])
        assert r.ok == expected, (a, b)
        if expected:
            assert r[x] == a and r[y] == b
            assert bool(r[probe]) == (a >= 23)
    m &= x >= 20
    r = m.solve()
    assert r.ok and r[x] >= 20 and r[x] ** 2 == r[y] ** 2 + 192


def test_correlated_piecewise_outputs_narrow_common_source():
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", 0, 6)
    y, z = (m.int(n, 0, 60) for n in ("y", "z"))
    fvals = (0, 2, 1, 4, 3, 6, 5)
    gvals = (5, 4, 3, 2, 1, 0, 6)
    f = x.piecewise(base_value=10 * fvals[0], steps={i: 10 * fvals[i] for i in range(1, 7)})
    g = x.piecewise(base_value=10 * gvals[0], steps={i: 10 * gvals[i] for i in range(1, 7)})
    m &= f == y
    m &= g == z
    m &= y + z == 60
    m.compile()
    facts = m._semantic.session.facts
    assert facts.domains[m._semantic.owners["int", id(x)]].small(10) == (1, 3, 5)
    cnf = m.to_cnf()
    assert cnf.nv <= 1485
    assert len(cnf.clauses) <= 4194
    for i in range(7):
        r = m.solve(assumptions=[x == i])
        assert r.ok == (fvals[i] + gvals[i] == 6)
        if r.ok:
            assert r[y] == 10 * fvals[i] and r[z] == 10 * gvals[i]


def _domain(m, x):
    s = m._semantic
    return s.session.facts.domains[s.owners["int", id(x)]]


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("incremental", [False, True])
def test_native_table_facts_cooperate_with_arithmetic(threshold, incremental):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", 0, 20), m.int("y", 0, 20)
    allowed = [(1, 10), (2, 8), (3, 10), (4, 8)]
    relation = m.table([x, y], allowed=allowed)
    assert not m._semantic.session.facts.relations
    m &= relation
    if incremental:
        m.compile()
        assert m._semantic.session.facts.relations
    m &= x + y == 12
    m.compile()
    assert _domain(m, x).size == 1 and _domain(m, x).lo == 4
    assert _domain(m, y).size == 1 and _domain(m, y).lo == 8
    try:
        assert m.solve(assumptions=[x == 4, y == 8]).ok
        assert not m.solve(assumptions=[x == 2]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("mode", ["unused", "guard", "negated", "iff", "implies"])
def test_table_facts_do_not_escape_scope(mode):
    m = Model()
    x, y = m.int("x", 0, 2), m.int("y", 0, 2)
    g = m.bool("g")
    allowed = {(0, 0), (1, 2)}
    relation = m.table([x, y], allowed=allowed)
    if mode == "guard":
        m &= relation.only_if(g)
    elif mode == "negated":
        m &= ~relation
    elif mode == "iff":
        m &= relation.iff(g)
    elif mode == "implies":
        m &= relation.implies(g)
    m &= x + y <= 3
    m.compile()
    try:
        for a, b, enabled in product(range(3), range(3), (False, True)):
            valid = (a, b) in allowed
            expected = (a + b <= 3) and {
                "unused": True,
                "guard": not enabled or valid,
                "negated": not valid,
                "iff": valid == enabled,
                "implies": not valid or enabled,
            }[mode]
            assert m.solve(assumptions=[x == a, y == b, g if enabled else ~g]).ok == expected
    finally:
        m.close_incremental()


def test_connected_globals_infer_without_explicit_arithmetic():
    m = Model()
    x, y, z = (m.int(n, 0, 4) for n in ("x", "y", "z"))
    m &= m.vector([x, y, z]).all_different()
    m &= m.table([x, y], allowed=[(0, 1), (1, 0)])
    m.compile()
    assert (_domain(m, x).lo, _domain(m, x).hi) == (0, 1)
    assert (_domain(m, y).lo, _domain(m, y).hi) == (0, 1)
    assert (_domain(m, z).lo, _domain(m, z).hi) == (2, 4)
    try:
        for a, b, c in product(range(5), repeat=3):
            assert m.solve(assumptions=[x == a, y == b, z == c]).ok == (
                (a, b) in ((0, 1), (1, 0)) and c >= 2
            )
    finally:
        m.close_incremental()


@pytest.mark.parametrize("kind", ["regular", "mdd", "short_table"])
def test_bounded_languages_feed_finite_activity(kind):
    from hermax.model.globals.table import STAR

    m = Model()
    x, y = (m.int(n, 0, 3) for n in ("x", "y"))
    if kind == "regular":
        c = m.regular([x, y], [(0, 0, 1), (0, 1, 2), (1, 3, 3), (2, 1, 3)], 0, [3])
        allowed = {(0, 3), (1, 1)}
    elif kind == "mdd":
        c = m.mdd([x, y], [(0, 0, 1), (0, 1, 2), (1, 3, 3), (2, 1, 3)], 0)
        allowed = {(0, 3), (1, 1)}
    else:
        c = m.short_table([x, y], allowed=[(0, STAR), (1, 1)])
        allowed = {(0, b) for b in range(4)} | {(1, 1)}
    m &= c
    m &= x + y == 2
    m.compile()
    expected = {(a, b) for a, b in allowed if a + b == 2}
    assert _domain(m, x).size == len({a for a, b in expected})
    try:
        for a, b in product(range(4), repeat=2):
            assert m.solve(assumptions=[x == a, y == b]).ok == ((a, b) in expected)
    finally:
        m.close_incremental()


def test_global_affine_laws_are_visible_before_lowering():
    m = Model()
    a, b, c = (m.int(n, 0, 10) for n in ("a", "b", "c"))
    m &= m.all_equal([a, b])
    m &= m.cumulative([a], [2], [1], 1, ends=[c])
    m &= b == 3
    m.compile()
    assert _domain(m, a).lo == _domain(m, a).hi == 3
    assert _domain(m, c).lo == _domain(m, c).hi == 5
    r = m.solve()
    assert r.ok and (r[a], r[b], r[c]) == (3, 3, 5)


def test_closed_gcc_shares_count_conservation():
    m = Model()
    xs = [m.int("x" + str(i), 0, 1) for i in range(3)]
    a, b = (m.int(n, 0, 3) for n in ("a", "b"))
    m &= m.gcc(xs, [0, 1], [a, b], closed=True)
    m &= a == 2
    m.compile()
    assert _domain(m, b).lo == _domain(m, b).hi == 1
    r = m.solve()
    assert r.ok and r[a] == 2 and r[b] == 1


def test_dynamic_gcc_capacity_support():
    m = Model()
    x, y = (m.int(n, 0, 1) for n in ("x", "y"))
    z = m.int("z", 0, 3)
    a, b = (m.int(n, 0, 3) for n in ("a", "b"))
    m &= m.gcc([x, y, z], [0, 1], [a, b])
    m &= a == 1
    m &= b == 1
    m.compile()
    assert (_domain(m, z).lo, _domain(m, z).hi) == (2, 3)
    for i, j, k in product(range(2), range(2), range(4)):
        assert m.solve(assumptions=[x == i, y == j, z == k]).ok == (i != j and k >= 2)
    m.close_incremental()


def test_large_language_reacts_to_arithmetic():
    m = Model()
    xs = [m.int("x" + str(i), 0, 1) for i in range(20)]
    # No adjacent ones; far more than 256 accepted words.
    m &= m.regular(xs, [(0, 0, 0), (0, 1, 1), (1, 0, 0)], 0, [0, 1])
    m &= xs[0] == 1
    m.compile()
    assert _domain(m, xs[1]).hi == 0
    assert m.solve(assumptions=[xs[1] == 0]).ok
    assert not m.solve(assumptions=[xs[1] == 1]).ok
    m.close_incremental()


def test_variable_element_projects_index():
    m = Model()
    i = m.int("i", 0, 2)
    a, b, c = (m.int(n, l, h) for n, l, h in (("a", 0, 2), ("b", 4, 6), ("c", 8, 10)))
    v = m.int("v", 0, 10)
    m &= m.element([a, b, c], i) == v
    m &= v == 5
    m.compile()
    assert _domain(m, i).lo == _domain(m, i).hi == 1
    r = m.solve()
    assert r.ok and r[i] == 1 and r[b] == 5


def test_precedence_restricts_first_occurrence():
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    m &= m.precedence([x, y, z], [1, 2, 3])
    m &= x + y == 3
    m.compile()
    assert _domain(m, x).lo == _domain(m, x).hi == 1
    assert _domain(m, y).lo == _domain(m, y).hi == 2


def test_forced_resource_order_is_affine():
    m = Model()
    x = m.int("x", 0, 3)
    y = m.int("y", 2, 4)
    m &= m.no_overlap([x, y], [3, 2])
    m &= y <= 3
    m.compile()
    assert _domain(m, x).hi == 0
    assert _domain(m, y).lo == 3


def test_dynamic_exception_capacity_support():
    m = Model()
    x, y = (m.int(n, 1, 2) for n in ("x", "y"))
    z = m.int("z", 0, 3)
    m &= m.all_different_except([x, y, z], [0])
    m &= z >= 1
    m.compile()
    assert _domain(m, z).lo == _domain(m, z).hi == 3
    assert m.solve().ok
    m.close_incremental()


@pytest.mark.parametrize("conditional", [False, True])
def test_reservoir_final_level_facts_respect_scope(conditional):
    m = Model()
    x, y = (m.int(n, 0, 2) for n in ("x", "y"))
    p, q, g = (m.bool(n) for n in ("p", "q", "g"))
    relation = m.reservoir([x, y], [1, -1], 0, 0, presence=[p, q])
    m &= relation.only_if(g) if conditional else relation
    m &= p
    m.compile()
    try:
        for a, b, enabled, other in product(range(3), range(3), (False, True), (False, True)):
            assert m.solve(
                assumptions=[x == a, y == b, g if enabled else ~g, q if other else ~q]
            ).ok == ((conditional and not enabled) or (other and a == b))
    finally:
        m.close_incremental()


@pytest.mark.parametrize("mode", ["plain", "guard", "negated", "iff"])
def test_variable_element_fact_scope(mode):
    m = Model()
    a, b = (m.int(n, l, h) for n, l, h in (("a", 0, 1), ("b", 2, 3)))
    i, v = m.int("i", -1, 2), m.int("v", 0, 3)
    g = m.bool("g")
    relation = m.element([a, b], i) == v
    m &= {
        "plain": lambda: relation,
        "guard": lambda: relation.only_if(g),
        "negated": lambda: ~relation,
        "iff": lambda: relation.iff(g),
    }[mode]()
    m &= v <= 2
    m.compile()
    try:
        for x, y, k, w, on in product(range(2), range(2, 4), range(-1, 3), range(4), (False, True)):
            valid = k in (0, 1) and (x, y)[k] == w
            expected = (
                w <= 2
                and {
                    "plain": valid,
                    "guard": not on or valid,
                    "negated": not valid,
                    "iff": valid == on,
                }[mode]
            )
            assert (
                m.solve(assumptions=[a == x, b == y, i == k, v == w, g if on else ~g]).ok
                == expected
            )
    finally:
        m.close_incremental()


def test_precedence_propagates_required_earlier_occurrences():
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    m &= m.precedence([x, y, z], [1, 2, 3])
    m &= z == 3
    m.compile()
    assert _domain(m, x).lo == _domain(m, x).hi == 1
    assert _domain(m, y).lo == _domain(m, y).hi == 2
    assert m.solve().ok


def test_incremental_global_only_batch_uses_committed_relations():
    m = Model()
    x, y, z = (m.int(n, 0, 4) for n in ("x", "y", "z"))
    m &= m.table([x, y], allowed=[(0, 1), (1, 0)])
    m.compile()
    m &= m.vector([x, y, z]).all_different()
    m.compile()
    assert (_domain(m, z).lo, _domain(m, z).hi) == (2, 4)
    assert m.solve().ok
    m.close_incremental()


@pytest.mark.parametrize("reverse", [False, True])
def test_structural_preference_retains_richer_global(reverse):
    m = Model()
    xs = [m.int("x" + str(i), 0, 3) for i in range(4)]
    parent = m.vector(xs).all_different()
    child = m.vector(xs[:2]).all_different()
    for c in (child, parent) if reverse else (parent, child):
        m &= c
    m.compile()
    assert m._semantic.last["global_subsumed"] == 1
    try:
        for w in product(range(4), repeat=4):
            assert m.solve(assumptions=[x == v for x, v in zip(xs, w)]).ok == (len(set(w)) == 4)
    finally:
        m.close_incremental()


def test_circuit_implies_distinct_but_not_reverse():
    m = Model()
    xs = [m.int("x" + str(i), 0, 3) for i in range(4)]
    m &= m.vector(xs).all_different()
    m &= m.circuit(xs)
    m.compile()
    assert m._semantic.last["global_subsumed"] == 1
    assert not m.solve(assumptions=[x == v for x, v in zip(xs, (1, 0, 3, 2))]).ok
    assert m.solve(assumptions=[x == v for x, v in zip(xs, (1, 2, 3, 0))]).ok
    m.close_incremental()


def test_table_projection_subsumption_and_incremental_history():
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    rows = [(0, 1, 2), (1, 2, 0), (2, 0, 1)]
    m &= m.table([x, y, z], allowed=rows)
    m.compile()
    before = len(m.to_cnf().clauses)
    m &= m.table([z, x], allowed=[(c, a) for a, b, c in rows])
    m.compile()
    assert m._semantic.last["global_subsumed"] == 1
    assert len(m.to_cnf().clauses) == before
    for w in product(range(4), repeat=3):
        assert m.solve(assumptions=[v == k for v, k in zip((x, y, z), w)]).ok == (w in rows)
    m.close_incremental()


def test_global_affine_assertion_preferred():
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    from hermax.model.expressions import PBExpr

    m &= PBExpr.from_item(x) == y
    m &= m.all_equal([x, y, z])
    m.compile()
    assert m._semantic.last["global_affine_removed"] == 1
    for a, b, c in product(range(4), repeat=3):
        assert m.solve(assumptions=[x == a, y == b, z == c]).ok == (a == b == c)
    m.close_incremental()


@pytest.mark.parametrize("guarded", [True, False])
def test_structural_subsumption_never_uses_scoped_global(guarded):
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    g = m.bool("g")
    parent = m.vector([x, y, z]).all_different()
    m &= parent.only_if(g) if guarded else ~parent
    m &= m.vector([x, y]).all_different()
    m.compile()
    for a, b, c, on in product(range(4), range(4), range(4), (False, True)):
        valid = len({a, b, c}) == 3
        expected = a != b and ((not on or valid) if guarded else not valid)
        assert m.solve(assumptions=[x == a, y == b, z == c, g if on else ~g]).ok == expected
    m.close_incremental()


def test_all_equal_subsumption_uses_equality_span():
    m = Model()
    x, y, z = (m.int(n, 0, 3) for n in ("x", "y", "z"))
    m &= m.all_equal([x, z])
    m &= m.all_equal([x, y, z])
    m.compile()
    assert m._semantic.last["global_subsumed"] == 1
    for a, b, c in product(range(4), repeat=3):
        assert m.solve(assumptions=[x == a, y == b, z == c]).ok == (a == b == c)
    m.close_incremental()


def test_strict_order_global_supplies_distinctness():
    m = Model()
    x, y, z = (m.int(n, 0, 4) for n in ("x", "y", "z"))
    m &= m.vector([x, y, z]).all_different()
    m &= m.increasing([x, y, z], strict=True)
    m.compile()
    assert m._semantic.last["global_subsumed"] == 1
    for a, b, c in product(range(5), repeat=3):
        assert m.solve(assumptions=[x == a, y == b, z == c]).ok == (a < b < c)
    m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_incremental_history_crosses_table_and_arithmetic(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z = (m.int(n, 0, 4) for n in ("x", "y", "z"))
    m &= m.table([x, y], allowed=[(0, 1), (1, 3)])
    m &= m.all_equal([y, z])
    m.compile()
    m &= x == 0
    m.compile()
    assert _domain(m, y).lo == _domain(m, y).hi == 1
    assert _domain(m, z).lo == _domain(m, z).hi == 1
    try:
        for a, b, c in product(range(5), repeat=3):
            assert m.solve(assumptions=[x == a, y == b, z == c]).ok == ((a, b, c) == (0, 1, 1))
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("kind", ["table", "affine"])
def test_retained_global_implies_affine_query(threshold, kind):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z = [m.int(n, 0, 8) for n in ("x", "y", "z")]
    if kind == "table":
        rows = [(a, 8 - a, (2 * a) % 9) for a in range(9)]
        m &= m.table([x, y, z], allowed=rows)
        m &= x + y == 8
    else:
        rows = [(a, a, a) for a in range(9)]
        m &= m.all_equal([x, y, z])
        m &= x + 2 * y - 3 * z <= 0
    m.compile()
    assert m._semantic.last["global_affine_removed"] == 1
    try:
        for a, b, c in product(range(9), repeat=3):
            assert m.solve(assumptions=[x == a, y == b, z == c]).ok == ((a, b, c) in rows)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("kind", ["table", "affine"])
@pytest.mark.parametrize("mode", ["guard", "negated", "iff"])
def test_scoped_global_cannot_witness_affine_deletion(kind, mode):
    m = Model()
    x, y, z = [m.int(n, 0, 2) for n in ("x", "y", "z")]
    g = m.bool("g")
    if kind == "table":
        rows = [(0, 2, 1), (1, 1, 2), (2, 0, 0)]
        c = m.table([x, y, z], allowed=rows)
        m &= x + y == 2
        holds = lambda a, b, c: a + b == 2
    else:
        rows = [(a, a, a) for a in range(3)]
        c = m.all_equal([x, y, z])
        m &= x + 2 * y - 3 * z <= 0
        holds = lambda a, b, c: a + 2 * b - 3 * c <= 0
    m &= {"guard": lambda: c.only_if(g), "negated": lambda: ~c, "iff": lambda: c.iff(g)}[mode]()
    m.compile()
    assert m._semantic.last.get("global_affine_removed", 0) == 0
    try:
        for a, b, c, on in product(range(3), range(3), range(3), (False, True)):
            valid = (a, b, c) in rows
            expected = (
                holds(a, b, c)
                and {"guard": not on or valid, "negated": not valid, "iff": valid == on}[mode]
            )
            assert m.solve(assumptions=[x == a, y == b, z == c, g if on else ~g]).ok == expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("mixed", [False, True])
def test_combined_global_activity_certifies_arithmetic(threshold, mixed):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z, t = (m.int(n, 0, 3) for n in ("x", "y", "z", "t"))
    rows = [(a, 3 - a) for a in range(4)]
    if mixed:
        m &= m.all_equal([x, z])
        m &= m.table([z, y], allowed=rows)
        m &= x + y == 3
    else:
        m &= m.table([x, y], allowed=rows)
        m &= m.table([z, t], allowed=rows)
        m &= x + y + z + t == 6
    m.compile()
    assert m._semantic.last["global_affine_removed"] == 1
    try:
        for a, b, c, d in product(range(4), repeat=4):
            expected = (a == c and c + b == 3) if mixed else (a + b == 3 and c + d == 3)
            assert m.solve(assumptions=[x == a, y == b, z == c, t == d]).ok == expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("lookup", [False, True])
def test_overlapping_relations_correlate_arithmetic(threshold, lookup):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, u, v = (m.int(n, 0, 1) for n in ("x", "y", "u", "v"))
    z = m.int("z", 0, 2)
    if lookup:
        # The coordinates are shared in different orders.
        m &= m.nd_element([[0, 1], [1, 0]], [u, v]) == x
        m &= m.nd_element([[1, 0], [0, 1]], [v, u]) == y
    else:
        m &= m.table([x, u, v], allowed=[(a ^ b, a, b) for a, b in product(range(2), repeat=2)])
        m &= m.table(
            [v, y, u], allowed=[(b, 1 - (a ^ b), a) for a, b in product(range(2), repeat=2)]
        )
    m &= x + y == z
    m.compile()
    s = m._semantic
    d = s.session.facts.domains[s.owners["int", id(z)]]
    assert d.lo == d.hi == 1
    try:
        for a, b, c, d, e in product(range(2), range(2), range(2), range(2), range(3)):
            expected = a == c ^ d and b == 1 - (c ^ d) and e == 1
            assert m.solve(assumptions=[x == a, y == b, u == c, v == d, z == e]).ok == expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("mode", ["hard", "guard", "negated", "iff"])
def test_weighted_gcc_activity_respects_scope(threshold, mode):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = list(m.int_vector("item", 4, 1, 3))
    counts = [m.int("count" + str(i), c, c) for i, c in enumerate((1, 2, 1))]
    z = m.int("total", 0, 50)
    g = m.bool("guard")
    c = m.gcc(x, [1, 2, 3], counts, closed=True)
    m &= {
        "hard": lambda: c,
        "guard": lambda: c.only_if(g),
        "negated": lambda: ~c,
        "iff": lambda: c.iff(g),
    }[mode]()
    m &= sum((i + 1) * v for i, v in enumerate(x)) == z
    m.compile()
    if mode == "hard":
        assert (_domain(m, z).lo, _domain(m, z).hi) == (17, 23)
    try:
        for w in product(range(1, 4), repeat=4):
            valid = tuple(w.count(v) for v in (1, 2, 3)) == (1, 2, 1)
            total = sum((i + 1) * v for i, v in enumerate(w))
            for active in (False, True):
                expected = {
                    "hard": valid,
                    "guard": not active or valid,
                    "negated": not valid,
                    "iff": valid == active,
                }[mode]
                r = m.solve(
                    assumptions=[*(v == a for v, a in zip(x, w)), z == total, g if active else ~g]
                )
                assert r.ok == expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_weighted_gcc_variable_load_cost(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = list(m.int_vector("item", 3, 1, 3))
    counts = list(m.int_vector("count", 3, 0, 2))
    z = m.int("total", -20, 50)
    m &= m.gcc(x, [1, 2, 3], counts, closed=True)
    m &= sum(a * v for a, v in zip((1, 2, 4), x)) + 3 * counts[0] - 5 * counts[2] == z
    m.compile()
    worlds = [w for w in product(range(1, 4), repeat=3) if all(w.count(v) <= 2 for v in (1, 2, 3))]
    values = [
        sum(a * v for a, v in zip((1, 2, 4), w)) + 3 * w.count(1) - 5 * w.count(3) for w in worlds
    ]
    assert (_domain(m, z).lo, _domain(m, z).hi) == (min(values), max(values))
    try:
        for w in product(range(1, 4), repeat=3):
            r = m.solve(assumptions=[v == a for v, a in zip(x, w)])
            assert r.ok == (w in worlds)
            if r.ok:
                assert r[z] == sum(a * v for a, v in zip((1, 2, 4), w)) + 3 * w.count(
                    1
                ) - 5 * w.count(3)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("reified", [False, True])
def test_prepared_language_reused_after_domain_narrowing(monkeypatch, threshold, reified):
    from hermax.model.globals import automata
    from hermax.model.compilation.presolve.kernels import Language

    original = automata._regular_layers
    calls = []

    def count(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(automata, "_regular_layers", count)
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = list(m.int_vector("word", 9, 0, 1))
    # Nondeterministic language: an accepting path reads at least one 1.
    edges = [(0, 0, 0), (0, 1, 0), (0, 1, 1), (1, 0, 1), (1, 1, 1)]
    c = m.regular(x, edges, 0, [1])
    assert isinstance(c.facts().relations[0][1], Language)
    g = m.bool("guard")
    m &= c.iff(g) if reified else c
    m &= x[0] == 0
    m &= x[1] == 0
    m.compile()
    assert len(calls) == 1
    try:
        for w in product(range(2), repeat=7):
            assumptions = [v == a for v, a in zip(x[2:], w)]
            if reified:
                for active in (False, True):
                    assert m.solve(assumptions=[*assumptions, g if active else ~g]).ok == (
                        active == any(w)
                    )
            else:
                assert m.solve(assumptions=assumptions).ok == any(w)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("polarity", [False, True])
def test_guarded_difference_cycle_disables_orientation(threshold, polarity):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z = (m.int(n, 0, 6) for n in ("x", "y", "z"))
    g = m.bool("arc")
    on = g if polarity else ~g
    m &= x + 1 <= y
    m &= y + 1 <= z
    m &= (z + 1 <= x).only_if(on)
    m &= (y >= x + 3).only_if(~on)
    m.compile()
    assert _domain(m, z).lo == 4
    try:
        for a, b, c in product(range(7), repeat=3):
            for v in (False, True):
                expected = v != polarity and a + 3 <= b and b + 1 <= c
                assert m.solve(assumptions=[x == a, y == b, z == c, g if v else ~g]).ok == expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("mode", ["hard", "guard", "negated", "iff"])
def test_weighted_language_sum_scope(threshold, mode):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = list(m.int_vector("word", 10, 0, 1))
    z = m.int("total", 0, 10)
    g = m.bool("guard")
    # More than 256 accepting words, so retain a layered graph.
    edges = [(a, v, a + v) for a in range(7) for v in (0, 1) if a + v <= 6]
    c = m.regular(x, edges, 0, [4, 5, 6])
    m &= {
        "hard": lambda: c,
        "guard": lambda: c.only_if(g),
        "negated": lambda: ~c,
        "iff": lambda: c.iff(g),
    }[mode]()
    m &= sum_expr(x) == z
    m.compile()
    if mode == "hard":
        assert (_domain(m, z).lo, _domain(m, z).hi) == (4, 6)
    try:
        for w in product(range(2), repeat=10):
            valid = 4 <= sum(w) <= 6
            for active in (False, True):
                expected = {
                    "hard": valid,
                    "guard": not active or valid,
                    "negated": not valid,
                    "iff": valid == active,
                }[mode]
                assert (
                    m.solve(
                        assumptions=[
                            *(v == a for v, a in zip(x, w)),
                            z == sum(w),
                            g if active else ~g,
                        ]
                    ).ok
                    == expected
                )
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("mode", ["hard", "guard", "negated", "iff"])
def test_resource_energy_scope(threshold, mode):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    starts = list(m.int_vector("start", 3, 0, 1))
    cap = m.int("capacity", 0, 3)
    g = m.bool("guard")
    c = m.cumulative(starts, [2] * 3, [1] * 3, cap)
    m &= {
        "hard": lambda: c,
        "guard": lambda: c.only_if(g),
        "negated": lambda: ~c,
        "iff": lambda: c.iff(g),
    }[mode]()
    m.compile()
    if mode == "hard":
        assert _domain(m, cap).lo >= 2
    try:
        for w in product(range(2), repeat=3):
            for capacity, active in product(range(4), (False, True)):
                valid = all(sum(s <= t < s + 2 for s in w) <= capacity for t in range(3))
                expected = {
                    "hard": valid,
                    "guard": not active or valid,
                    "negated": not valid,
                    "iff": valid == active,
                }[mode]
                assert (
                    m.solve(
                        assumptions=[
                            *(v == a for v, a in zip(starts, w)),
                            cap == capacity,
                            g if active else ~g,
                        ]
                    ).ok
                    == expected
                )
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_optional_energy_uses_signed_presence(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    starts = list(m.int_vector("start", 3, 0, 1))
    a, b, c = (m.bool(n) for n in ("a", "b", "c"))
    cap = m.int("capacity", 0, 2)
    m &= m.cumulative(starts, [2] * 3, [1] * 3, cap, presence=[a, ~b, c])
    m &= a
    m &= ~b
    m.compile()
    assert _domain(m, cap).lo == 2
    try:
        for w in product(range(2), repeat=3):
            for av, bv, cv, capacity in product(range(2), range(2), range(2), range(3)):
                flags = (av, 1 - bv, cv)
                valid = (
                    av
                    and not bv
                    and all(
                        sum(f for f, s in zip(flags, w) if s <= t < s + 2) <= capacity
                        for t in range(3)
                    )
                )
                assert m.solve(
                    assumptions=[
                        *(v == x for v, x in zip(starts, w)),
                        a if av else ~a,
                        b if bv else ~b,
                        c if cv else ~c,
                        cap == capacity,
                    ]
                ).ok == bool(valid)
    finally:
        m.close_incremental()


def test_energy_presence_descriptor_snapshots_literal_aliases():
    from hermax.model.expressions import Literal

    m = Model()
    starts = list(m.int_vector("start", 3, 0, 1))
    a, b = m.bool("a"), m.bool("b")
    alias = Literal(m, a.id, "alias", True)
    cap = m.int("capacity", 0, 3)
    c = m.cumulative(starts, [2] * 3, [1] * 3, cap, presence=[a, alias, b])
    m &= c
    alias.polarity = False
    m &= a
    m &= ~b
    m.compile()
    assert _domain(m, cap).lo == 2
    assert not m.solve(assumptions=[cap == 1]).ok
    assert m.solve(assumptions=[cap == 2]).ok


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("large_batch", [False, True])
def test_exact_alternative_activity_removes_only_tautologies(threshold, large_batch):
    from dataclasses import replace

    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", -2, 5), m.int("y", 0, 7)
    if large_batch:
        m._semantic.session.policy = replace(m._semantic.session.policy, max_terms=1)
    g = m.bool("g")
    p = x == -2
    q = x == 0
    t = y == 3
    # Endpoint aliases, repeated predicates, negation and negative weights.
    fx = 5 * p + 3 * p - 4 * q + 2 * ~q + 7 * (x == 4)
    fy = 9 * t + 2 * (y == 4) - 3 * (y == 7)
    # max(fx)=10, max(fy)=9. The next assertion is redundant.
    m &= fx + fy <= 19
    # This one is not redundant and must retain the guard.
    m &= (fx + fy <= 12).only_if(g)
    m.compile()
    for a, b, on in product(range(-2, 6), range(8), (False, True)):
        value = (
            8 * (a == -2)
            - 4 * (a == 0)
            + 2 * (a != 0)
            + 7 * (a == 4)
            + 9 * (b == 3)
            + 2 * (b == 4)
            - 3 * (b == 7)
        )
        r = m.solve(assumptions=[x == a, y == b, g if on else ~g])
        assert r.ok == (not on or value <= 12)
        if r.ok:
            assert r[x] == a and r[y] == b and bool(r[p]) == (a == -2)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("value", [0, 1, 2])
@pytest.mark.parametrize("mode", ["hard", "guard", "negated", "iff"])
def test_occurrence_load_activity_signed_and_scoped(threshold, value, mode):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = list(m.int_vector("item", 4, 0, 2))
    counts = [
        m.int(f"count{i}", 1, 2) if i == value else m.int(f"count{i}", 0, 4) for i in range(3)
    ]
    g = m.bool("guard")
    global_ = m.gcc(x, [0, 1, 2], counts, closed=True)
    m &= {
        "hard": lambda: global_,
        "guard": lambda: global_.only_if(g),
        "negated": lambda: ~global_,
        "iff": lambda: global_.iff(g),
    }[mode]()
    z = m.int("load", -20, 30)
    weights = (3, 5, 8, 11)
    m &= z == sum_expr(w * (v == value) for w, v in zip(weights, x))
    m.compile()
    if mode == "hard":
        assert (_domain(m, z).lo, _domain(m, z).hi) == (3, 19)
    for world in product(range(3), repeat=4):
        total = sum(w * (v == value) for w, v in zip(weights, world))
        valid = 1 <= world.count(value) <= 2
        for on in (False, True):
            # For a negated/reified GCC, set all counts to the actual counts
            # when feasible; if the declared count bounds exclude that tuple,
            # choose an admissible different count to witness the false case.
            actual = [world.count(i) for i in range(3)]
            if not valid:
                actual[value] = 1
            r = m.solve(
                assumptions=[
                    *(v == a for v, a in zip(x, world)),
                    *(v == a for v, a in zip(counts, actual)),
                    z == total,
                    g if on else ~g,
                ]
            )
            expected = {
                "hard": valid,
                "guard": not on or valid,
                "negated": not valid,
                "iff": valid == on,
            }[mode]
            assert r.ok == expected
            if r.ok:
                assert r[z] == total
    m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("barrier", ["none", "compile", "solve"])
@pytest.mark.parametrize("closed", [False, True])
def test_occurrence_conservation_load_survives_incremental_barriers(threshold, barrier, closed):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    items = list(m.int_vector("item", 4, 0, 2))
    counts = list(m.int_vector("count", 2, 0, 2))
    m &= m.gcc(items, [0, 1], counts, closed=closed)
    try:
        if barrier == "compile":
            m.compile()
        elif barrier == "solve":
            assert m.solve().ok
        load = m.int("load", 0, 21)
        weights = (2, 3, 7, 9)
        m &= load == sum_expr(w * (x == 1) for w, x in zip(weights, items))
        m.compile()
        assert (_domain(m, load).lo, _domain(m, load).hi) == (5 if closed else 0, 16)
        for world in product(range(3), repeat=4):
            total = sum(w for w, x in zip(weights, world) if x == 1)
            expected = (
                world.count(0) <= 2 and world.count(1) <= 2 and (not closed or 2 not in world)
            )
            r = m.solve(assumptions=[*(x == v for x, v in zip(items, world)), load == total])
            assert r.ok == expected
            if r.ok:
                assert r[load] == total
        # An assumption must never become a permanent count fact.
        assert m.solve().ok
    finally:
        m.close_incremental()

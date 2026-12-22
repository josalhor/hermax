"""Strict materialization permissions and regressions at native intake boundaries."""

import pytest

from hermax.model import MaterializationError, Model


def strict_model(threshold=None):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    return m


@pytest.mark.parametrize("threshold", [None, 2])
def test_guard_rejects_allocation_before_mutating_state(threshold):
    m = strict_model(threshold)
    x = m.int("x", -10, 10)
    y = m.int("y", 0, 10)
    p = m.product(x, y)
    before = m._top_id(), len(m._hard)

    with pytest.raises(MaterializationError):
        x._materialize_encoding()
    with pytest.raises(MaterializationError):
        p._materialize()
    with pytest.raises(MaterializationError):
        m._prepare_encoding()

    assert x._encoding_pending and y._encoding_pending
    assert not p._ready
    assert (m._top_id(), len(m._hard)) == before
    assert m._compilation_depth == 0

    m &= x == -2
    m &= y == 3
    assert m.solve()[p] == -6


@pytest.mark.parametrize("barrier", ["compile", "prepare", "solve", "to_cnf", "to_wcnf"])
def test_public_compilation_boundaries(barrier):
    m = strict_model()
    x = m.int("x", 0, 100)
    m &= x == 3
    try:
        getattr(m, barrier)()
        assert not x._encoding_pending
        assert m._compilation_depth == 0
        assert m.solve()[x] == 3
    finally:
        m.close_incremental()


def test_explicit_inspection_is_reentrant_and_exception_safe():
    m = strict_model()
    x = m.int("x", 0, 10)
    y = m.int("y", 0, 10)
    c = x + y == 5
    with pytest.raises(MaterializationError):
        c._compile_clauses()
    assert c._compiled is None
    with pytest.raises(RuntimeError, match="deliberate"):
        with m.physical_inspection():
            c.clauses()
            assert m._compilation_depth == 1
            raise RuntimeError("deliberate")
    assert m._compilation_depth == 0

    # Posting a previously inspected relation must not lower it again.
    m &= c
    z = m.int("z", 0, 10)
    with pytest.raises(MaterializationError):
        z._materialize_encoding()
    assert z._encoding_pending
    m &= z == 4
    result = m.solve()
    assert result.ok and result[x] + result[y] == 5 and result[z] == 4


def test_native_realization_requires_explicit_inspection():
    m = strict_model()
    x, y = m.int("x", 0, 10), m.int("y", 0, 10)
    relation = m.all_equal([x, y])
    with pytest.raises(MaterializationError):
        relation._realize()
    assert relation._compiled is None
    list(relation.iter_enforcement_dimacs())
    assert relation._compiled is not None
    assert m._compilation_depth == 0


def test_secondary_binary_channels_are_guarded():
    m = strict_model()
    x = m.int("x", 0, 10)
    m.compile()
    with pytest.raises(MaterializationError):
        x._get_binary_view()
    with m.physical_inspection():
        assert x._get_binary_view()
    assert x._get_binary_view()  # A cached channel is only an observation.


def test_eager_switch_is_an_explicit_barrier():
    m = strict_model()
    x = m.int("x", 0, 10)
    m.set_eager_compilation(True)
    assert not x._encoding_pending
    y = m.int("y", 0, 10)
    assert not y._encoding_pending
    m.set_eager_compilation(False)
    z = m.int("z", 0, 10)
    with pytest.raises(MaterializationError):
        z._materialize_encoding()
    assert z._encoding_pending


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("direction", ["antecedent", "consequent"])
def test_composed_pb_implication_after_compile(threshold, direction):
    m = strict_model(threshold)
    x = m.int("x", 0, 10)
    m.compile()
    q = x // 3
    flag, other = m.bool(), m.bool()
    if direction == "antecedent":
        m &= (q == 2).implies(flag)
        m &= ~flag
    else:
        m &= (flag | other).implies(q == 2)
        m &= flag

    assert q._realized is None
    try:
        for value in (5, 6, 8, 9):
            expected = (value // 3 == 2) == (direction == "consequent")
            result = m.solve(assumptions=[x == value])
            assert result.ok is expected
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_transitive_integer_definition_after_compile(threshold):
    m = strict_model(threshold)
    x = m.int("x", 0, 100)
    m &= x >= 4
    m &= x <= 8
    m.compile()

    a = x >= 6
    flag = m.bool()
    m._register_literal_definition(flag, a.iff(flag))
    with pytest.raises(MaterializationError):
        m._ensure_literal_def_realized(a)
    m &= flag
    assert a.id not in m._realized_literal_defs
    assert flag.id not in m._realized_literal_defs
    try:
        assert not m.solve(assumptions=[x == 5]).ok
        assert m.solve(assumptions=[x == 6]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("tiered", [False, True])
def test_integer_predicate_objective_after_compile(threshold, tiered):
    m = strict_model(threshold)
    x = m.int("x", 0, 100)
    m &= x >= 4
    m &= x <= 8
    m.compile()

    a = x >= 6
    flag = m.bool()
    m._register_literal_definition(flag, a.iff(flag))
    objective = m.tier_obj if tiered else m.obj
    term = objective.add(flag, weight=3)
    assert term._pending
    assert a.id not in m._realized_literal_defs
    try:
        result = m.solve()
        assert result.ok and result.cost == 0 and result[x] < 6
    finally:
        m.close_incremental()


def test_compilation_guard_is_unconditional(monkeypatch):
    monkeypatch.setenv("HERMAX_STRICT_COMPILATION", "0")
    m = Model()
    x = m.int("x", 0, 2)
    with pytest.raises(MaterializationError):
        x._materialize_encoding()
    assert x._encoding_pending
    assert not hasattr(m, "set_strict_compilation")
    m.compile()
    assert not x._encoding_pending


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("compiled", [False, True])
def test_mixed_table_native_lowering_waits_for_barrier(threshold, compiled):
    m = strict_model(threshold)
    x = m.int("x", -2, 2)
    flag = m.bool("flag")
    if compiled:
        m.compile()

    condition = m.table([x, flag], allowed=[(0, True), (1, False)])
    m &= condition
    # The actual posted snapshot is pending, not just the original descriptor.
    assert m._semantic.session.pending
    if not compiled:
        assert x._encoding_pending
    try:
        assert m.solve(assumptions=[x == 0, flag]).ok
        assert not m.solve(assumptions=[x == 0, ~flag]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
def test_table_independence_probe_does_not_materialize_product(threshold):
    m = strict_model(threshold)
    x, y = m.int("x", -2, 2), m.int("y", -2, 2)
    p = m.product(x, y)
    b = m.bool("b")
    from hermax.model.globals.table import _TableRows, _independent_columns

    rows = [(a * c, a, bool(c % 2)) for a in range(-2, 3) for c in range(-2, 3)]
    assert not _independent_columns(_TableRows(m, [p, x, b], rows))
    condition = m.table([p, x, b], allowed=rows)
    m &= condition
    assert not p._ready
    assert x._encoding_pending and y._encoding_pending
    assert m.solve().ok
    m.close_incremental()


@pytest.mark.parametrize("tiered", [False, True])
def test_numeric_reweight_after_solve_stays_symbolic(tiered):
    m = strict_model()
    x = m.int("x", -5, 5)
    objective = m.tier_obj if tiered else m.obj
    term = objective.add(2 * x + 3, weight=3)
    m &= x >= 1
    try:
        assert m.solve().cost == 15
        for weight in (7, 0, 4):
            before = m._top_id(), len(m._hard)
            objective.update(term, weight=weight)
            assert (m._top_id(), len(m._hard)) == before
            result = m.solve()
            assert result.ok
            # A zero-only tier can legitimately become an ordinary SAT model.
            assert (result.cost if result.cost is not None else 0) == 5 * weight
    finally:
        m.close_incremental()


def test_full_threshold_objective_defers_binary_channel():
    m = strict_model()
    x = m.int("x", 0, 32)
    m.compile()
    expr = sum(x >= k for k in range(1, 33))
    m.obj = expr
    assert x._binary_view is None
    m.compile()
    assert x._binary_view is not None
    assert m.solve().cost == 0
    m.close_incremental()


def test_no_overlap_descriptor_stays_deferred_with_fixed_endpoints():
    m = strict_model()
    a = m.interval("a", start=0, duration=1, end=1)
    b = m.interval("b", start=2, duration=1, end=3)
    m &= a.no_overlap(b)
    assert m._semantic.session.pending
    assert m.solve().ok
    m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("preprocess", [False, True])
@pytest.mark.parametrize(
    "mode",
    [
        "pb_iff",
        "eq_implies",
        "composition",
        "indicator",
        "clause_source",
        "group",
        "negation",
        "nested_definition",
        "pb_inspection",
        "group_inspection",
    ],
)
def test_boolean_builders_with_new_integer_predicates_after_compile(threshold, preprocess, mode):
    m = strict_model(threshold)
    x = m.int("x", 0, 20)
    # Compact in the default mode first, then exercise the switch. New
    # predicates on the compact owner still have semantic definitions.
    m &= x >= 3
    m &= x <= 9
    m.prepare()
    m.set_preprocessing(preprocess)
    a = x >= 6
    b, g = m.bool("b"), m.bool("g")
    if mode == "pb_iff":
        c = (a + b <= 1).iff(g)
        expected = lambda v, w, h: h == (v + w <= 1)
    elif mode == "eq_implies":
        c = (a + b == 1).implies(g)
        expected = lambda v, w, h: v + w != 1 or h
    elif mode == "composition":
        c = (a + b <= 1).iff(g) & (b | g)
        expected = lambda v, w, h: h == (v + w <= 1) and (w or h)
    elif mode == "indicator":
        c = (b + g <= 1).iff(a)
        expected = lambda v, w, h: v == (w + h <= 1)
    elif mode == "clause_source":
        c = (a | b).implies(g + b <= 1)
        expected = lambda v, w, h: not (v or w) or h + w <= 1
    elif mode == "group":
        c = ((a | b) & b).iff(g)
        expected = lambda v, w, h: h == ((v or w) and w)
    elif mode == "negation":
        c = ~((a + b <= 1).iff(g))
        expected = lambda v, w, h: h != (v + w <= 1)
    elif mode == "nested_definition":
        m._register_literal_definition(g, (a + b <= 1).iff(g))
        c = g
        expected = lambda v, w, h: h and v + w <= 1
    elif mode == "pb_inspection":
        c = a + b <= 1
        c.clauses()
        expected = lambda v, w, h: v + w <= 1
    else:
        c = (a + b <= 1).iff(g)
        list(c.iter_enforcement_dimacs())
        expected = lambda v, w, h: h == (v + w <= 1)
    m &= c
    assert a.id not in m._realized_literal_defs
    try:
        import itertools

        for value, w, h in itertools.product(range(3, 10), (False, True), (False, True)):
            r = m.solve(assumptions=[x == value, b if w else ~b, g if h else ~g])
            assert r.ok == bool(expected(value >= 6, w, h))
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("preprocessing", [False, True])
@pytest.mark.parametrize("via_definition", [False, True])
def test_inspected_nested_group_keeps_deferred_predicate_dependencies(
    threshold, preprocessing, via_definition
):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 10)
    m &= x >= 3
    m &= x <= 7
    m.compile()
    m.set_preprocessing(preprocessing)
    p = x == 4
    g, h = m.bool("g"), m.bool("h")
    # The inspected outer group caches a deferred inner group. Its raw
    # rows are not necessarily the actual enforcement rows.
    group = (m.table([x], allowed=[(4,)]) & p).only_if(g)
    tuple(group.iter_enforcement_dimacs())
    assert p.id not in m._realized_literal_defs
    if via_definition:
        m._register_literal_definition(h, group)
        assert m._definitions.requires_compilation([h.id])
        m &= h
    else:
        m &= group.iff(h)
    assert p.id not in m._realized_literal_defs
    try:
        for value in range(3, 8):
            for active in (False, True):
                expected = not active or value == 4
                for hv in (False, True):
                    result = m.solve(assumptions=[x == value, g if active else ~g, h if hv else ~h])
                    assert result.ok == ((hv and expected) if via_definition else hv == expected)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("preprocessing", [False, True])
@pytest.mark.parametrize("kind", ["table", "xor", "xor_many", "ite", "circuit"])
@pytest.mark.parametrize("mode", ["hard", "iff", "negated", "soft"])
def test_boolean_globals_keep_deferred_predicates_after_compile(
    threshold, preprocessing, kind, mode
):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", 0, 10)
    m &= x >= 3
    m &= x <= 7
    m.prepare()
    m.set_preprocessing(preprocessing)
    p = x == 4
    g, h = m.bool("g"), m.bool("h")
    fixed = []
    if kind == "table":
        c = m.table([p, g], allowed=[(1, 1)])
    elif kind == "xor":
        c = m.xor([p, g])
    elif kind == "xor_many":
        a, b, d = m.bool("a"), m.bool("b"), m.bool("d")
        c = m.xor([p, g, a, b, d])
        fixed = [a, ~b, d]
    elif kind == "ite":
        c = m.ite(p, g, False)
    else:
        c = m.circuit_arcs([(0, 1, p), (1, 0, g)])
    assert p.id not in m._realized_literal_defs
    if mode == "hard":
        m &= c
    elif mode == "iff":
        m &= c.iff(h)
    elif mode == "negated":
        m &= ~c
    else:
        with pytest.warns(FutureWarning):
            m.obj.add_soft(c, weight=2)
    assert p.id not in m._realized_literal_defs
    try:
        for value in range(3, 8):
            for gv in (False, True):
                expected = (value == 4) != gv if kind.startswith("xor") else (value == 4) and gv
                for hv in (False, True):
                    result = m.solve(
                        assumptions=[x == value, g if gv else ~g, h if hv else ~h, *fixed]
                    )
                    if mode == "soft":
                        assert result.ok and result.cost == 2 * (not expected)
                    elif mode == "iff":
                        assert result.ok == (expected == hv)
                    else:
                        assert result.ok == (expected if mode == "hard" else not expected)
    finally:
        m.close_incremental()

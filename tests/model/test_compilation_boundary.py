"""Strict materialization permissions and regressions at native intake boundaries."""

import pytest

from hermax.model import MaterializationError, Model


def strict_model(threshold=None):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    m.set_strict_compilation(True)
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


def test_guard_environment_opt_in(monkeypatch):
    monkeypatch.setenv("HERMAX_STRICT_COMPILATION", "1")
    m = Model()
    x = m.int("x", 0, 2)
    with pytest.raises(MaterializationError):
        x._materialize_encoding()
    m.set_strict_compilation(False)
    x._materialize_encoding()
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

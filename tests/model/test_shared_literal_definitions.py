import pytest

from hermax.model import Clause, ClauseGroup, Model
from hermax.model.expressions import _requires_deferred_dependencies


@pytest.mark.parametrize("choices", [3, 10, 100, 500, 1000])
@pytest.mark.parametrize("nullable", [False, True])
def test_enum_domain_definition_is_posted_once(choices, nullable):
    m = Model()
    value = m.enum("value", choices=list(range(choices)), nullable=nullable)
    definition = next(iter(m._pending_literal_defs.values()))
    expected = tuple(definition.iter_enforcement_dimacs())
    formula = m.to_cnf()
    assert tuple(map(tuple, formula.clauses)) == expected
    assert m.to_cnf().clauses == formula.clauses
    m &= value == choices - 1
    result = m.solve()
    assert result.ok and result[value] == choices - 1
    m &= value != choices - 1
    assert not m.solve().ok


def test_shared_enum_dependencies_are_visited_once(monkeypatch):
    m = Model()
    x = m.int("x", 0, 4)
    predicate = x == 2
    enum = m.enum("choice", list(range(1000)))
    ids = [lit.id for lit in enum._choice_lits.values()]
    group = m._definitions.pending[ids[0]]
    visits = 0
    original = type(group._clauses).__iter__

    def count(rows):
        nonlocal visits
        if rows is group._clauses:
            visits += 1
        return original(rows)

    with monkeypatch.context() as patch:
        patch.setattr(type(group._clauses), "__iter__", count)
        assert not m._definitions.requires_compilation(ids)
        assert visits == 1
        assert m._definitions.requires_compilation([*ids, predicate.id])
    assert m.solve(assumptions=[enum == 42, predicate])[enum] == 42
    m.close_incremental()


def test_posting_an_enum_choice_realizes_its_shared_domain_once():
    m = Model()
    value = m.enum("value", choices=list(range(500)))
    definition = next(iter(m._pending_literal_defs.values()))
    m &= value == 42
    assert len(m.to_cnf().clauses) == len(definition) + 1
    assert m.solve()[value] == 42


def test_shared_definitions_still_realize_external_dependencies():
    m = Model()
    x = m.int("x", 0, 4)
    m.compile()
    dependency = x == 1
    a, b = m.bool("a"), m.bool("b")
    definition = ClauseGroup(m, [Clause(m, [~a, dependency]), Clause(m, [~b, a])])
    m._register_literal_definition(a, definition)
    m._register_literal_definition(b, definition)
    before = len(m._hard)
    m &= b
    m &= ~dependency
    assert len(m.to_cnf().clauses) - before == 7
    assert not m.solve().ok


def test_cyclic_shared_definitions_are_each_posted_once():
    m = Model()
    a, b, c = m.bool("a"), m.bool("b"), m.bool("c")
    shared = ClauseGroup(m, [Clause(m, [~a, c]), Clause(m, [~b, a])])
    dependent = ClauseGroup(m, [Clause(m, [~c, b])])
    m._register_literal_definition(a, shared)
    m._register_literal_definition(b, shared)
    m._register_literal_definition(c, dependent)
    assert len(m.to_cnf().clauses) == 3
    m &= a
    m &= ~b
    assert not m.solve().ok


def test_incremental_definition_barrier_does_not_scan_history():
    class NoHistoryScan(dict):
        def __iter__(self):
            raise AssertionError("scanned historical definitions")

    m = Model()
    xs = [m.int(f"x{i}", 0, 7) for i in range(100)]
    predicates = [x == 2 for x in xs]
    m.prepare()
    registry = m._definitions
    assert all(p.id in registry.realized for p in predicates)
    registry.pending = NoHistoryScan(registry.pending)
    try:
        for x in xs[:10]:
            pred = x == 3
            assert m.solve(assumptions=[pred]).ok
            assert not m.solve(assumptions=[pred, x == 2]).ok
            assert m.solve(assumptions=[x == 2]).ok
        assert not registry._new_ids
        assert len(registry.realized) == len(registry.pending)
    finally:
        m.close_incremental()


def test_definition_barrier_retries_and_handles_new_definitions(monkeypatch):
    from hermax.model.expressions import DeferredClauseGroup

    m = Model()
    a, b = m.bool("a"), m.bool("b")
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("test definition builder failure")
        m._register_literal_definition(b, ClauseGroup(m, [Clause(m, [b])]))
        return ClauseGroup(m, [Clause(m, [a])])

    m._register_literal_definition(a, DeferredClauseGroup(m, build, semantic_deferred=True))
    with pytest.raises(RuntimeError, match="test definition builder failure"):
        m.compile()
    assert a.id not in m._realized_literal_defs
    m.compile()
    assert calls == 2
    assert {a.id, b.id} <= m._realized_literal_defs
    assert not m._definitions._new_ids
    assert len(m.to_cnf().clauses) == 2


def test_multi_operand_dependency_check_shares_one_walk(monkeypatch):
    m = Model()
    x = m.int("x", 0, 4)
    predicate = x == 2
    enum = m.enum("choice", list(range(1000)))
    choices = list(enum._choice_lits.values())
    group = m._definitions.pending[choices[0].id]
    original = type(group._clauses).__iter__
    visits = 0

    def count(rows):
        nonlocal visits
        if rows is group._clauses:
            visits += 1
        return original(rows)

    with monkeypatch.context() as patch:
        patch.setattr(type(group._clauses), "__iter__", count)
        assert not _requires_deferred_dependencies(*choices)
        assert visits == 1
        assert _requires_deferred_dependencies(*choices, predicate)
    assert predicate.id not in m._realized_literal_defs
    assert m.solve(assumptions=[enum == 42, predicate])[enum] == 42
    m.close_incremental()


def test_realization_walk_preserves_live_dependencies_and_postorder():
    from hermax.model.expressions import DeferredClauseGroup

    m = Model()
    a, b, c, ordinary = [m.bool() for _ in range(4)]
    rows = [(-a.id, ordinary.id), (-a.id, b.id), (-a.id, c.id)]
    root = ClauseGroup._from_dimacs_trusted(m, rows)
    m._register_literal_definition(a, root)

    def build():
        m._register_literal_definition(c, ClauseGroup._from_dimacs_trusted(m, [(c.id,)]))
        return ClauseGroup._from_dimacs_trusted(m, [(b.id,)])

    m._register_literal_definition(b, DeferredClauseGroup(m, build))
    m._definitions.realize_id(m, a.id)
    assert list(map(tuple, m._hard)) == [(b.id,), (c.id,), *rows]
    assert m._definitions.realized == {a.id, b.id, c.id}
    assert not m._definitions.active
    m.compile()
    assert list(map(tuple, m._hard)) == [(b.id,), (c.id,), *rows]

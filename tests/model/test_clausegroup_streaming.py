import itertools
import pytest
from hermax.model import Model, Clause, ClauseGroup
import hermax.model.expressions as expressions
from hermax.internal._clause_storage import ClauseStorage
from hermax.model.globals.common import _flatten


def test_existing_clause_tuples_are_streamed_without_copying(monkeypatch):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    clause = Clause(m, [a, ~b])
    original = expressions._ClauseStorage
    seen = []

    def storage(rows):
        assert not isinstance(rows, (list, tuple))
        iterator = iter(rows)
        first = next(iterator)
        assert first is clause.dimacs
        seen.append(True)
        return original(itertools.chain([first], iterator))

    monkeypatch.setattr(expressions, "_ClauseStorage", storage)
    group = ClauseGroup(m, [clause, Clause(m, [])])
    assert seen
    assert list(group.iter_enforcement_dimacs()) == [clause.dimacs, ()]


@pytest.mark.parametrize("bad", [True, 0, 1.5, "1"])
def test_raw_clause_validation_is_preserved(bad):
    with pytest.raises((TypeError, ValueError)):
        ClauseGroup(Model(), [[bad]])


def test_foreign_clause_is_still_rejected():
    owner, other = Model(), Model()
    with pytest.raises(ValueError):
        ClauseGroup(other, [Clause(owner, [owner.bool("x")])])


@pytest.mark.parametrize("reserve", [False, True])
def test_raw_rows_reserve_ids_and_snapshot_input(reserve):
    m = Model()
    rows = [[17, -19], []]
    group = ClauseGroup(m, iter(rows), reserve_aux_ids=reserve)
    rows[0][0] = 100
    assert list(group.iter_enforcement_dimacs()) == [(17, -19), ()]
    assert m.bool("after").id == (20 if reserve else 1)


def test_fact_rows_are_shared_without_aliasing_input_or_group_lists():
    model = Model()
    supplied = [[1, -2, 1]]
    group = ClauseGroup(model, [(1,)], amo_groups=supplied)
    copied = group._copy()
    supplied[0][0] = 9
    group.extend(ClauseGroup(model, [(2,)], amo_groups=[[-2, 3]]), inplace=True)

    assert group._amo_groups == [(1, -2, 1), (-2, 3)]
    assert copied._amo_groups == [(1, -2, 1)]
    assert copied._amo_groups[0] is group._amo_groups[0]
    assert group.only_if(model.bool())._amo_groups == []


def test_deferred_snapshots_release_built_closures_independently():
    from copy import copy
    from weakref import ref

    class Payload:
        pass

    model = Model()

    def deferred():
        payload = Payload()

        def build():
            return ClauseGroup(model, [(payload.literal_id,)])

        payload.literal_id = model.bool().id
        return expressions.DeferredClauseGroup(model, build), ref(payload), payload.literal_id

    group, payload, literal_id = deferred()
    snapshot = copy(group)
    assert list(group.iter_enforcement_dimacs()) == [(literal_id,)]
    assert payload() is not None
    assert list(snapshot.iter_enforcement_dimacs()) == [(literal_id,)]
    assert payload() is None


def test_global_flatten_preserves_packed_storage_without_iteration(monkeypatch):
    m = Model()
    first = ClauseGroup(m, [[1, -2], [3]], amo_groups=[[1, 2]])
    second = ClauseGroup(m, [[4, 5]], eo_groups=[[4, 5]])

    def no_python_rows(self):
        raise AssertionError("materialized packed rows in Python")

    with monkeypatch.context() as patch:
        patch.setattr(ClauseStorage, "__iter__", no_python_rows)
        merged = _flatten(m, [first, second])
    assert list(merged.iter_enforcement_dimacs()) == [(1, -2), (3,), (4, 5)]
    assert merged._amo_groups == [(1, 2)]
    assert merged._eo_groups == [(4, 5)]

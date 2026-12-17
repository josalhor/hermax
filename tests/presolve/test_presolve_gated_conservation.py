"""Proof-by-enumeration tests for gated conservation, without a SAT backend."""

from itertools import product

import pytest

from hermax.model.compilation.presolve.guarded import gated_conservation
from hermax.model.compilation.presolve.engine import Row
from hermax.model.compilation.presolve.planner import Entry


def gated(row, active, guard=4):
    return Entry(row, hard=False, guard=(guard, active))


def premises(active=1):
    return [
        Entry(Row.make([(0, 1), (1, 2)], 3, 3)),
        gated(Row.make([(0, 1), (2, -1)], 0, 0), active),
        gated(Row.make([(1, 1), (3, -1)], 0, 0), active),
        gated(Row.make([(2, 1)], 0, 0), 1 - active),
        gated(Row.make([(3, 1)], 0, 0), 1 - active),
    ]


@pytest.mark.parametrize("active", [0, 1])
def test_gated_conservation_is_implied_for_all_assignments(active):
    entries = premises(active)
    rows, _ = gated_conservation(entries, {0, 1, 2, 3}, {4})
    assert rows == (
        Row.make(
            [(2, 1), (3, 2), (4, -3 if active else 3)],
            0 if active else 3,
            0 if active else 3,
        ),
    )
    count = 0
    for values in product(range(4), range(4), range(4), range(4), range(2)):
        if all(e.row.holds(values) for e in entries if e.hard or values[e.guard[0]] == e.guard[1]):
            count += 1
            assert all(r.holds(values) for r in rows)
    assert count > 0


@pytest.mark.parametrize("missing", range(5))
def test_requires_all_premises(missing):
    entries = premises()
    del entries[missing]
    assert gated_conservation(entries, {0, 1, 2, 3}, {4})[0] == ()


def test_different_guard_does_not_close_partition():
    entries = premises()
    entries[-1] = gated(Row.make([(3, 1)], 0, 0), 0, guard=5)
    assert gated_conservation(entries, {0, 1, 2, 3}, {4, 5})[0] == ()


def test_budget_does_not_emit_partial_equations():
    for budget in range(40):
        result, work = gated_conservation(premises(), {0, 1, 2, 3}, {4}, work=budget)
        assert work <= budget
        assert len(result) <= 1
        if result:
            assert result == gated_conservation(premises(), {0, 1, 2, 3}, {4})[0]

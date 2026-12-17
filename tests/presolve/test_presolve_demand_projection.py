"""Demand projections are consequences, including complemented activation flags."""

from itertools import product
import random

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.guarded import project_demands
from _presolve_test_target.engine import Domain, Row
from _presolve_test_target.planner import Entry


def row(terms, lo=None, hi=None):
    return Entry(Row.make(terms, lo, hi))


def gated(terms, guard):
    return Entry(Row.make(terms, 0, 0), hard=False, guard=guard)


def check(entries, domains, integer_ids, bool_ids, **kwargs):
    inferred, used = project_demands(entries, domains, integer_ids, bool_ids, **kwargs)
    checked = 0
    for values in product(*(range(d.lo, d.hi + 1) for d in domains)):
        if all(
            e.row.holds(values)
            for e in entries
            if e.hard or e.guard is not None and values[e.guard[0]] == e.guard[1]
        ):
            assert all(r.holds(values) for r, _ in inferred), (entries, values, inferred)
        checked += 1
    return inferred, used, checked


def test_capacity_projection_crosses_demand_rows():
    # The first capacity is active on a positive literal, the second on a
    # negative literal. Each column has exact demand 2, each row capacity 3.
    entries = [
        row([(2, 1), (4, 1)], 2, 2),
        row([(3, 1), (5, 1)], 2, 2),
        row([(2, 1), (3, 1), (0, -3)], hi=0),
        row([(4, 1), (5, 1), (1, 3)], hi=3),
    ]
    domains = [Domain(0, 1)] * 2 + [Domain(0, 2)] * 4
    inferred, _, _ = check(entries, domains, {2, 3, 4, 5}, {0, 1})
    assert inferred == ((Row.make([(0, 1), (1, -1)], lo=1), "capacity_demand"),)
    for i in range(len(entries)):
        incomplete = entries[:i] + entries[i + 1 :]
        check(incomplete, domains, {2, 3, 4, 5}, {0, 1})
    for budget in range(128):
        _, used = project_demands(entries, domains, {2, 3, 4, 5}, {0, 1}, work=budget)
        assert used <= budget


def test_gated_copy_projection_and_missing_premises():
    # Two copies per source, with both guard polarities represented.
    entries = [row([(2, 1), (3, 2), (4, 1), (5, 2)], lo=3)]
    for source, target, flag, active in ((0, 2, 6, 1), (0, 3, 7, 0), (1, 4, 6, 1), (1, 5, 7, 0)):
        entries.extend(
            (
                gated([(source, 1), (target, -1)], (flag, active)),
                gated([(target, 1)], (flag, 1 - active)),
            )
        )
    domains = [Domain(0, 2)] * 6 + [Domain(0, 1)] * 2
    inferred, _, _ = check(entries, domains, set(range(6)), {6, 7})
    assert inferred == ((Row.make([(0, 1), (1, 1)], lo=1), "gated_copy_demand"),)
    for i in range(1, len(entries)):
        assert not project_demands(entries[:i] + entries[i + 1 :], domains, set(range(6)), {6, 7})[
            0
        ]
    # Do not publish an already posted bound.
    entries.append(row([(0, 1), (1, 1)], lo=1))
    assert not project_demands(entries, domains, set(range(6)), {6, 7})[0]


def test_random_weighted_capacity_certificates():
    rng = random.Random(1837)
    checked = emitted = 0
    for _ in range(300):
        entries = []
        for g, variables in ((0, (2, 3)), (1, (4, 5))):
            m = rng.randrange(1, 9)
            active = rng.randrange(2)
            entries.append(
                row(
                    [(i, rng.randrange(1, 4)) for i in variables] + [(g, -m if active else m)],
                    hi=0 if active else m,
                )
            )
        for pair in ((2, 4), (3, 5)):
            entries.append(row([(i, rng.randrange(1, 4)) for i in pair], lo=rng.randrange(1, 7)))
        domains = [Domain(0, 1)] * 2 + [Domain(0, 2)] * 4
        inferred, _, n = check(entries, domains, {2, 3, 4, 5}, {0, 1})
        checked += n
        emitted += len(inferred)
    assert checked == 97200 and emitted > 100


def test_scoped_capacity_and_ambiguous_capacity_owners_are_not_used():
    entries = [row([(0, 1), (1, 1)], lo=2), row([(0, 1), (1, 1), (2, -3)], hi=0)]
    domains = [Domain(0, 2)] * 2 + [Domain(0, 1)] * 2
    assert project_demands(entries, domains, {0, 1}, {2, 3})[0]
    entries.append(row([(0, 1), (3, -2)], hi=0))
    assert not project_demands(entries, domains, {0, 1}, {2, 3})[0]
    entries = [entries[0], Entry(entries[1].row, hard=False, guard=(3, 1))]
    assert not project_demands(entries, domains, {0, 1}, {2, 3})[0]


def test_minimum_load_from_cardinality_and_demand():
    # Three capacity groups, at most two active. Demand 5, capacity 3:
    # each active group must carry at least 2. Middle gate is complemented.
    flags = [(0, 1), (1, -1), (2, 1)]
    domains = [Domain(0, 1)] * 3 + [Domain(0, 3)] * 3
    entries = [
        row([(3, 1), (4, 1), (5, 1)], lo=5),
        row([(0, -3), (3, 1)], hi=0),
        row([(1, 3), (4, 1)], hi=3),
        row([(2, -3), (5, 1)], hi=0),
        row(flags, hi=1),
    ]
    inferred, _, _ = check(entries, domains, {3, 4, 5}, {0, 1, 2})
    loads = {r for r, kind in inferred if kind == "capacity_minimum_load"}
    assert loads == {
        Row.make([(3, 1), (0, -2)], lo=0),
        Row.make([(4, 1), (1, 2)], lo=2),
        Row.make([(5, 1), (2, -2)], lo=0),
    }
    for j in range(len(entries)):
        partial, _, _ = check(entries[:j] + entries[j + 1 :], domains, {3, 4, 5}, {0, 1, 2})
        assert not any(kind == "capacity_minimum_load" for _, kind in partial)
    for budget in range(250):
        _, used = project_demands(entries, domains, {3, 4, 5}, {0, 1, 2}, work=budget)
        assert used <= budget


def test_gated_allocation_uses_known_activation_capacity():
    entries = [row([(2, 1), (3, 2), (4, 1), (5, 2)], lo=5), row([(6, 1), (7, -1)], hi=0)]
    for source, target, flag, active in ((0, 2, 6, 1), (0, 3, 7, 0), (1, 4, 6, 1), (1, 5, 7, 0)):
        entries.extend(
            (
                gated([(source, 1), (target, -1)], (flag, active)),
                gated([(target, 1)], (flag, 1 - active)),
            )
        )
    domains = [Domain(0, 3)] * 6 + [Domain(0, 1)] * 2
    # At most one of b6 and not b7 is active. The weighted
    # multiplier is at most 2, not the independent sum 3.
    expected = Row.make([(0, 2), (1, 2)], lo=5)
    inferred, _, _ = check(entries, domains, set(range(6)), {6, 7})
    assert (expected, "gated_copy_demand") in inferred
    for budget in (0, 10, 50, 100, 200, 500, 30000):
        inferred, used, _ = check(entries, domains, set(range(6)), {6, 7}, work=budget)
        assert used <= budget


def test_signed_activation_bounds_are_sound():
    from _presolve_test_target.guarded import activation_upper
    from _presolve_test_target.engine import record_row

    rng = random.Random(971)
    for _ in range(300):
        gates = [
            (rng.randrange(4), rng.randrange(2), rng.randrange(1, 8))
            for _ in range(rng.randrange(1, 8))
        ]
        flags = sorted(set((i, a) for i, a, _ in gates))
        terms = [(i, 1 if a else -1) for i, a in flags]
        r = Row.make(terms, hi=rng.randrange(-2, 5))
        known = {}
        record_row(known, r)
        upper = activation_upper(known, gates)
        for w in product(range(2), repeat=4):
            if r.holds(w):
                assert sum(c for i, a, c in gates if w[i] == a) <= upper

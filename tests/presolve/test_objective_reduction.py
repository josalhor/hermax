"""The objective shift is an equality, not merely an optimality argument."""

import itertools
import random

from hermax.model.compilation.presolve.engine import Row
from hermax.model.objective.reduction import shift_cost


def test_transport_demand_shift_removes_unavoidable_cost():
    costs = {0: 7, 1: 11, 2: 9, 3: 6}
    rows = [Row.make([(0, 1), (1, 1)], 3, 3), Row.make([(2, 1), (3, 1)], 2, 2)]
    reduced, offset, shifts = shift_cost(costs, 5, rows)
    assert (reduced, offset, shifts) == ({1: 4, 2: 3}, 38, 2)
    for values in itertools.product(range(4), repeat=4):
        if all(r.holds(values) for r in rows):
            assert 5 + sum(c * values[i] for i, c in costs.items()) == (
                offset + sum(c * values[i] for i, c in reduced.items())
            )


def test_shifts_are_exact_for_random_signed_and_overlapping_equalities():
    rng = random.Random(241)
    for _ in range(300):
        witness = [rng.randrange(-1, 3) for _ in range(4)]
        costs = {i: rng.randrange(-8, 9) for i in range(4)}
        constant = rng.randrange(-4, 5)
        rows = []
        for j in range(4):
            a = [(i, rng.choice((-2, -1, 0, 1, 2))) for i in range(4)]
            rhs = sum(c * witness[i] for i, c in a)
            rows.append(Row.make(a, rhs, rhs))
        reduced, offset, _ = shift_cost(costs, constant, rows)
        assert all(abs(c) <= abs(costs[i]) and c * costs[i] > 0 for i, c in reduced.items())
        for values in itertools.product(range(-1, 3), repeat=4):
            if all(r.holds(values) for r in rows):
                assert constant + sum(c * values[i] for i, c in costs.items()) == (
                    offset + sum(c * values[i] for i, c in reduced.items())
                )


def test_inequality_and_missing_support_are_not_cost_equalities():
    costs = {0: 3, 1: 4}
    rows = [Row.make([(0, 1), (1, 1)], 2), Row.make([(0, 1), (1, 1), (2, 1)], 2, 2)]
    assert shift_cost(costs, 0, rows) == (costs, 0, 0)


def test_signed_exactly_one_groups_are_cost_equalities():
    rng = random.Random(251)
    checked = shifts = 0
    for _ in range(1500):
        n = 6
        planted = {i * rng.choice((-1, 1)) for i in range(1, n + 1)}
        groups = []
        for _ in range(rng.randrange(1, 7)):
            members = rng.sample(sorted(planted), rng.randrange(2, n + 1))
            group = [members[0], *(-lit for lit in members[1:])]
            rng.shuffle(group)
            groups.append(tuple(group))
        costs = {lit: rng.randrange(1, 20) for lit in range(-n, n + 1) if lit and rng.randrange(4)}
        offset = rng.randrange(10)
        reduced, new_offset, count = shift_cost(
            costs,
            offset,
            [Row(tuple((lit, 1) for lit in group), 1, 1) for group in groups],
            work=rng.choice((0, 10, 30, 30000)),
        )
        assert all(0 < c <= costs[i] for i, c in reduced.items())
        assert len(reduced) <= len(costs) - count
        assert sum(reduced.values()) + new_offset <= sum(costs.values()) + offset
        shifts += count
        for signs in itertools.product((-1, 1), repeat=n):
            assignment = {i * s for i, s in enumerate(signs, 1)}
            if not all(sum(lit in assignment for lit in group) == 1 for group in groups):
                continue
            assert offset + sum(c for i, c in costs.items() if i in assignment) == (
                new_offset + sum(c for i, c in reduced.items() if i in assignment)
            )
            checked += 1
    assert checked and shifts

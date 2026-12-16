"""Cost identities with signed, overlapping exact-one witnesses."""
from itertools import product
import random

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.onehot_cost import shift_onehot_cost


def index(groups):
    return lambda lit: (g for g in groups if lit in g)


def test_examples_and_budget():
    costs = {1: 7, -2: 8, 3: 10, 4: 5}
    groups = [(1, -2, 3), (3, 4)]
    assert shift_onehot_cost(costs, 2, index(groups)) == ({-2: 1, 4: 2}, 12, 2)
    assert shift_onehot_cost(costs, 2, index(groups), work=0) == (costs, 2, 0)
    assert shift_onehot_cost(costs, 2, index([(1, 2), (3, 5)])) == (costs, 2, 0)


def test_random_cost_identity():
    rng = random.Random(251)
    checked = shifts = 0
    for _ in range(1500):
        n = 6
        planted = {i * rng.choice((-1, 1)) for i in range(1, n+1)}
        groups = []
        for _ in range(rng.randrange(1, 7)):
            members = rng.sample(sorted(planted), rng.randrange(2, n+1))
            group = [members[0], *(-lit for lit in members[1:])]
            rng.shuffle(group)
            groups.append(tuple(group))
        costs = {lit: rng.randrange(1, 20) for lit in range(-n, n+1)
                 if lit and rng.randrange(4)}
        offset = rng.randrange(10)
        reduced, new_offset, count = shift_onehot_cost(costs, offset, index(groups),
                                                       work=rng.choice((0, 10, 30, 30000)))
        assert all(0 < c <= costs[i] for i, c in reduced.items())
        assert len(reduced) <= len(costs) - count
        assert sum(reduced.values()) + new_offset <= sum(costs.values()) + offset
        shifts += count
        for signs in product((-1, 1), repeat=n):
            assignment = {i * s for i, s in enumerate(signs, 1)}
            if not all(sum(lit in assignment for lit in group) == 1 for group in groups):
                continue
            assert offset + sum(c for i, c in costs.items() if i in assignment) == (
                new_offset + sum(c for i, c in reduced.items() if i in assignment))
            checked += 1
    assert checked == 7362 and shifts == 803

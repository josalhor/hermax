from itertools import product
import random

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.hard_units import cofactor_clause


def test_examples():
    assert cofactor_clause((-1, 2), {1}) == (2,)
    assert cofactor_clause((-1, -2, 3), {1, 2}) == (3,)
    assert cofactor_clause((1, 2), {1}) is None
    assert cofactor_clause((-1, -2), {1, 2}) == ()
    assert cofactor_clause((1,), {-1}) == (1,)
    row = (1, 2)
    assert cofactor_clause(row, {3}) is row


def test_random_prefixes():
    rng = random.Random(881)
    checked = 0
    for _ in range(500):
        rows = [tuple(rng.choice((-1, 1)) * rng.randrange(1, 7)
                      for _ in range(rng.randrange(1, 5))) for _ in range(20)]
        units = set()
        retained = []
        for row in rows:
            reduced = cofactor_clause(row, units)
            if reduced is not None:
                retained.append(reduced)
                if len(reduced) == 1:
                    units.add(reduced[0])
        for signs in product((-1, 1), repeat=6):
            assignment = {i*s for i, s in enumerate(signs, 1)}
            assert all(any(l in assignment for l in r) for r in rows) == all(
                any(l in assignment for l in r) for r in retained)
            checked += 1
    assert checked == 32000

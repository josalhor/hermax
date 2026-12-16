"""Exact local arithmetic reductions, tested without native encoders."""
from itertools import product
import operator
import random

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.queries import simplify_affine as query_simplify
from test_arithmetic import Domain


def simplify_affine(terms, op, rhs):
    return query_simplify(tuple((i, a) for i, a, _, _ in terms),
                          {i: Domain(l, u) for i, _, l, u in terms}, op, rhs)


OPS = {"<=": operator.le, "<": operator.lt, ">=": operator.ge,
       ">": operator.gt, "==": operator.eq, "!=": operator.ne}


def test_covering_and_constants():
    terms = [(0, 100, -2, 1), (1, 7, 0, 3), (2, 4, 0, 2)]
    assert simplify_affine(terms, ">=", -189) == (
        ((0, 11), (1, 7), (2, 4)), ">=", -11)
    assert simplify_affine(terms, "<", -200) is False
    assert simplify_affine(terms, ">=", -200) is True
    assert simplify_affine(terms, "!=", 200) is True
    assert simplify_affine(terms, "==", 200) is False
    assert simplify_affine(terms, "==", 0) is None


def test_random_assignments():
    rng = random.Random(183)
    checked = clipped = constants = 0
    for _ in range(1200):
        terms = [(i, rng.choice((-12, -5, -2, -1, 1, 2, 5, 12)),
                  l := rng.randrange(-3, 3), l + rng.randrange(4))
                 for i in range(rng.randrange(1, 5))]
        lo = sum(min(a*l, a*u) for _, a, l, u in terms)
        hi = sum(max(a*l, a*u) for _, a, l, u in terms)
        for op, cmp in OPS.items():
            rhs = rng.randrange(lo - 2, hi + 3)
            result = simplify_affine(terms, op, rhs)
            if result is None:
                continue
            if isinstance(result, bool):
                constants += 1
            else:
                reduced, new_op, target = result
                assert all(0 < abs(c) <= abs(a) for (_, c), (_, a, _, _) in zip(reduced, terms))
                assert sum(abs(c) for _, c in reduced) < sum(abs(a) for _, a, _, _ in terms)
                clipped += 1
            for values in product(*(range(l, u+1) for _, _, l, u in terms)):
                original = cmp(sum(a * values[i] for i, a, _, _ in terms), rhs)
                actual = result if isinstance(result, bool) else OPS[new_op](
                    sum(c * values[i] for i, c in reduced), target)
                assert actual == original, (terms, op, rhs, values, result)
                checked += 1
    assert checked == 34105 and clipped == 951 and constants == 2596

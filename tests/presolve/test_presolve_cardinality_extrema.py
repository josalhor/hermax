"""Exhaustive tests of the exact-cardinality PB reduction, without a solver."""
from dataclasses import dataclass
from itertools import product
import random
import unittest

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.cardinality_extrema import plan_cardinality_extrema, Reduction


@dataclass
class Item:
    lits: tuple
    weights: tuple | None
    bound: int
    cmp_op: str = "=="

    @property
    def is_cardinality(self):
        return self.weights is None or all(w == 1 for w in self.weights)

    def get_weights(self):
        return self.weights if self.weights is not None else (1,) * len(self.lits)

    def holds(self, assignment):
        value = sum(w for lit, w in zip(self.lits, self.get_weights()) if lit in assignment)
        return value == self.bound if self.cmp_op == "==" else value <= self.bound


class CardinalityExtremaTests(unittest.TestCase):
    def test_examples(self):
        card = Item((1, 2, 3, 4), None, 2)
        items = [
            card,
            Item((1, 2, 3, 4), (2, 5, 5, 8), 7),
            Item((1, 2, 3, 4), (2, 5, 5, 8), 13),
            Item((1, 2, 3, 4), (2, 5, 5, 8), 6, "<="),
            Item((1, 2, 3, 4), (2, 5, 5, 8), 13, "<="),
            Item((1, 2, 3, 4), (2, 5, 5, 8), 10),
        ]
        plan = plan_cardinality_extrema((i, item, False) for i, item in enumerate(items))
        self.assertEqual(plan, {
            1: Reduction(((1,), (-4,))), 2: Reduction(((-1,), (4,))),
            3: Reduction(((),)), 4: Reduction(),
            5: Reduction(residual=((2, 3, 4), (3, 3, 6), 6)),
        })

    def test_scoped_partial_and_alias_supports_not_used(self):
        card = Item((1, 2, 3), None, 1)
        target = Item((1, 2, 3), (2, 3, 4), 2)
        for entries in (
            [(0, card, True), (1, target, False)],
            [(0, card, False), (1, target, True)],
            [(0, Item((1, 2, -3), None, 1), False), (1, target, False)],
            [(0, Item((1, 1, 2), None, 1), False), (1, Item((1, 1, 2), (2, 3, 4), 2), False)],
            [(0, Item((1, -1, 2), None, 1), False), (1, Item((1, -1, 2), (2, 3, 4), 2), False)],
            [(0, card, False), (1, Item((1, 2), (2, 3), 2), False)],
        ):
            self.assertEqual(plan_cardinality_extrema(entries), {})
        self.assertEqual(plan_cardinality_extrema([(0, card, False), (1, target, False)], work=0), {})

    def test_exhaustive_assignments(self):
        rng = random.Random(29)
        checked = shifted = partials = 0
        for n in range(2, 8):
            for _ in range(20):
                lits = tuple(i if rng.randrange(2) else -i for i in range(1, n + 1))
                card = Item(lits, None, rng.randrange(1, n))
                reversed_support = rng.randrange(2)
                weighted_lits = tuple(-lit for lit in reversed(lits)) if reversed_support else tuple(reversed(lits))
                k = n - card.bound if reversed_support else card.bound
                weights = tuple(rng.randrange(1, 8) for _ in lits)
                for bound in range(sum(weights) + 2):
                    for cmp_op in ("<=", "=="):
                        item = Item(weighted_lits, weights, bound, cmp_op)
                        plan = plan_cardinality_extrema([(0, card, False), (1, item, False)])
                        if 1 not in plan:
                            continue
                        self.assertNotIn(0, plan)
                        reduction = plan[1]
                        residual = None if reduction.residual is None else Item(*reduction.residual, cmp_op)
                        if residual:
                            shifted += 1
                            self.assertLess(len(residual.lits), n)
                            self.assertLess(sum(residual.weights), sum(weights))
                            self.assertLess(residual.bound, bound)
                            self.assertLess(sum(residual.weights) - residual.bound, sum(weights) - bound)
                        for signs in product((-1, 1), repeat=n):
                            assignment = {i * s for i, s in enumerate(signs, 1)}
                            expected = card.holds(assignment) and item.holds(assignment)
                            actual = (
                                card.holds(assignment)
                                and all(any(l in assignment for l in clause) for clause in reduction.clauses)
                                and (residual is None or residual.holds(assignment))
                            )
                            self.assertEqual(expected, actual, (card, item, assignment, plan))
                            checked += 1
                        if residual and n <= 6:
                            # Any activity contradiction under a cardinality-feasible
                            # partial assignment survives the shift.
                            for values in product((-1, 0, 1), repeat=n):
                                t, u = values.count(1), values.count(0)
                                if not t <= k <= t + u:
                                    continue
                                vals = dict(zip(weighted_lits, values))
                                old_lo = sum(w for l, w in zip(item.lits, weights) if vals[l] == 1)
                                old_hi = sum(w for l, w in zip(item.lits, weights) if vals[l] >= 0)
                                new_lo = sum(w for l, w in zip(residual.lits, residual.weights) if vals[l] == 1)
                                new_hi = sum(w for l, w in zip(residual.lits, residual.weights) if vals[l] >= 0)
                                if old_lo > bound or (cmp_op == "==" and old_hi < bound):
                                    self.assertTrue(new_lo > residual.bound or (cmp_op == "==" and new_hi < residual.bound))
                                partials += 1
        self.assertEqual((checked, shifted, partials), (264128, 1056, 167278))

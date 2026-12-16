"""Solver-free checks of reification witnesses and signed indicator links."""
from itertools import product
import random
import unittest

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.reification_sharing import equality_key, plan_reification_sharing


class ReificationSharingTests(unittest.TestCase):
    def test_exact_pairs_only(self):
        key = equality_key([(0, 1), (1, -1)], 0)
        other = equality_key([(0, 1), (1, -1)], 1)
        self.assertEqual(key, equality_key([(1, 2), (0, -2)], 0))
        self.assertIsNone(equality_key([(0, 2), (1, -2)], 1))
        self.assertIsNone(equality_key([(0, 1), (0, -1)], 0))
        first = [(key, "==", 1), (key, "!=", -1)]
        self.assertEqual(plan_reification_sharing(first + [(key, "!=", 2), (key, "==", -2)]),
                         ((2, ((-1, -2), (1, 2))),))
        self.assertEqual(plan_reification_sharing(first + first), ((2, ()),))
        self.assertEqual(plan_reification_sharing(first + [(key, "==", -1), (key, "!=", 1)]),
                         ((2, ((),)),))
        for suffix in ([(key, "==", 2)], [(key, "==", 2), (key, "!=", 2)],
                       [(key, "==", 2), (other, "!=", -2)],
                       [(key, "==", 2), None, (key, "!=", -2)]):
            self.assertEqual(plan_reification_sharing(first + suffix), ())
        self.assertEqual(plan_reification_sharing(first + first, work=3), ())

    def test_random_batches_preserve_all_assignments(self):
        rng = random.Random(901)
        keys = [equality_key([(0, 1), (1, -1)], d) for d in (-1, 0, 1)]
        checked = 0
        for _ in range(250):
            descriptors = []
            for _ in range(8):
                key = rng.choice(keys)
                guard = rng.choice((-3, -2, -1, 1, 2, 3))
                op = rng.choice(("==", "!="))
                descriptors.append((key, op, guard))
                if rng.randrange(4):
                    descriptors.append((key, "!=" if op == "==" else "==", -guard))
                if rng.randrange(5) == 0:
                    descriptors.append(None)
            plan = dict(plan_reification_sharing(descriptors))
            skipped = set(plan) | {i + 1 for i in plan}
            for x, y, *signs in product(range(-1, 3), range(-1, 3), *[(-1, 1)] * 3):
                assignment = {i * s for i, s in enumerate(signs, 1)}

                def holds(row):
                    if row is None:
                        return True
                    (terms, rhs), op, guard = row
                    eq = sum(a * (x, y)[i] for i, a in terms) == rhs
                    return guard not in assignment or eq == (op == "==")

                expected = all(map(holds, descriptors))
                actual = all(holds(row) for i, row in enumerate(descriptors) if i not in skipped)
                actual &= all(any(lit in assignment for lit in clause)
                              for clauses in plan.values() for clause in clauses)
                self.assertEqual(expected, actual, (descriptors, plan, x, y, signs))
                checked += 1
        self.assertEqual(checked, 32_000)

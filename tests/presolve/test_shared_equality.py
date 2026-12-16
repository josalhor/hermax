"""Common equality and modular primitives; solver-free equivalence tests."""
from itertools import product
from random import Random
import unittest

from test_arithmetic import Domain, Row, eq
from _presolve_test_target.kernels import align_interval, linear_congruence, reduce_equality
from _presolve_test_target.engine import Engine
from _presolve_test_target.planner import Entry
from _presolve_test_target.projection import project_equalities
from _presolve_test_target.redundancy import prune


class SharedEqualityTests(unittest.TestCase):
    def test_congruence_and_alignment(self):
        for a, rhs, m in product(range(-7, 8), range(-9, 10), range(1, 10)):
            solution = linear_congruence(a, rhs, m)
            expected = tuple(x for x in range(-20, 21) if (a*x-rhs) % m == 0)
            if solution is None:
                self.assertFalse(expected)
                continue
            period, residue = solution
            lo, hi = align_interval(-20, 20, period, residue)
            self.assertEqual(tuple(range(lo, hi+1, period)), expected)

    def test_nondivisible_residual_is_not_a_zero_certificate(self):
        basis = {0: eq({0: 1, 1: 1}, 0)}
        r = eq({0: 1, 1: -1}, 1)
        result = reduce_equality(Row, r, basis, 32, 128, lambda n: None)
        self.assertIsNotNone(result)
        self.assertFalse(result.eq)
        entries = [Entry(basis[0]), Entry(r)]
        self.assertEqual(prune(entries, [True]*2, ())[0], (True, True))
        engine = Engine([Domain(-2, 2)]*2)
        for e in entries:
            engine.learn(e.row)
        self.assertTrue(engine.saturate().conflict)

    def test_row_span_and_protected_entries(self):
        a = Entry(eq({0: 1, 1: 1}, 3))
        b = Entry(eq({1: 1, 2: 1}, 4))
        implied = Entry(eq({0: 1, 2: -1}, -1))
        protected = Entry(implied.row, label="native_global_affine")
        self.assertEqual(prune([a, b, implied], (True,)*3, ())[0],
                         (True, True, False))
        self.assertTrue(prune([a, b, protected], (True,)*3, ())[0][-1])
        scoped = Entry(b.row, hard=False, guard=(3, 1))
        self.assertTrue(prune([a, scoped, implied], (True,)*3, ())[0][-1])
        self.assertTrue(prune([a, b, implied], (True, False, True), ())[0][-1])
        for budget in range(35):
            mask, stats = prune([a, b, implied], (True,)*3, (), budget=budget)
            self.assertLessEqual(stats["affine_work"], budget)
            self.assertTrue(mask[0] and mask[1])

    def test_projection_budget_never_overshoots(self):
        rows = [eq({0: 1, 1: 1}, 3), eq({1: 1, 2: 1}, 4)]
        expected = eq({0: 1, 2: -1}, -1)
        for budget in range(40):
            projected, stats = project_equalities(rows, {1}, work_limit=budget)
            self.assertLessEqual(stats["work"], budget)
            self.assertTrue(all(r == expected for r, _ in projected))

    def test_random_equivalence_and_projection(self):
        rng = Random(53)
        worlds = tuple(product(range(-2, 3), repeat=3))
        for _ in range(160):
            witness = rng.choice(worlds)
            rows = []
            for _ in range(5):
                a = {i: rng.randrange(-3, 4) for i in range(3)}
                rhs = sum(a[i]*witness[i] for i in a)
                rows.append(eq(a, rhs))
            entries = [Entry(r) for r in rows]
            mask, _ = prune(entries, (True,)*len(rows), ())
            projected, _ = project_equalities(rows, {1})
            for w in worlds:
                feasible = all(r.holds(w) for r in rows)
                self.assertEqual(feasible, all(r.holds(w) for r, k in zip(rows, mask) if k))
                if feasible:
                    self.assertTrue(all(r.holds(w) for r, _ in projected))
            self.assertTrue(all(i != 1 for r, _ in projected for i, _ in r.a))


if __name__ == "__main__":
    unittest.main()

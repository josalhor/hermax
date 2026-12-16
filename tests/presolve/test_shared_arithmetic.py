"""Exact arithmetic primitives and bounded relation locality."""
import unittest
from itertools import product

from test_arithmetic import Domain, Row
from _presolve_test_target.kernels import isolate, residual_bounds, intersect_bounds, covers_bounds
from _presolve_test_target.planner import Entry, Facts, Policy


class SharedArithmeticTests(unittest.TestCase):
    def test_isolate_exhaustive(self):
        bounds = [None, *range(-5, 6)]
        for a, lo, hi in product(range(-4, 5), bounds, bounds):
            if not a:
                continue
            l, h = isolate(a, lo, hi)
            for x in range(-8, 9):
                self.assertEqual((lo is None or lo <= a*x) and (hi is None or a*x <= hi),
                                 (l is None or l <= x) and (h is None or x <= h))

    def test_domain_restriction_exhaustive(self):
        worlds = tuple(range(-3, 4))
        bounds = [None, *worlds]
        domains = [
            Domain.finite(v for i, v in enumerate(worlds) if mask & (1 << i))
            for mask in range(1, 1 << len(worlds))
        ]
        domains += [Domain(lo, hi) for lo in worlds for hi in worlds if lo <= hi]
        for d in domains:
            values = d.small(10)
            for lo, hi, support in product(bounds, bounds, (None, (-2, 0, 2), ())):
                result = d.intersect(lo, hi, support)
                expected = tuple(v for v in values
                                 if (lo is None or v >= lo) and (hi is None or v <= hi)
                                 and (support is None or v in support))
                actual = () if result is None else result.small(10)
                self.assertEqual(actual, expected)
            self.assertIs(d.intersect(), d)

    def test_interval_helpers(self):
        self.assertEqual(residual_bounds(4, 7, 0, 10, 0, 3), (-3, 7))
        self.assertEqual(intersect_bounds(None, 4, 2, None), (2, 4))
        self.assertTrue(covers_bounds(2, 4, 1, None))
        self.assertFalse(covers_bounds(None, 4, 1, None))

    def test_pending_and_committed_relations_use_same_incidence_walk(self):
        facts = Facts()
        for _ in range(4):
            facts.atom(Domain(0, 1))
        facts.record_distinct((1, 2))
        pending = ((2, 3), (0, 1))
        atoms = {0}
        _, selected, _ = facts._select_relations(atoms, 100, pending)
        self.assertEqual(atoms, {0, 1, 2, 3})
        self.assertEqual(set(selected), {(0, 1), (1, 2), (2, 3)})
        for budget in range(50):
            atoms = {0}
            _, selected, work = facts._select_relations(atoms, budget, pending)
            self.assertLessEqual(work, budget)
            self.assertTrue(all(set(v) <= atoms for v in selected))
        plan = facts.plan([Entry(Row.make({0: 1}, 0, 0))], Policy(finite=True),
                          pending_distinct=pending)
        self.assertFalse(plan.conflict)
        self.assertEqual([plan.narrowed[i].lo for i in range(4)], [0, 1, 0, 1])
        self.assertEqual([plan.narrowed[i].hi for i in range(4)], [0, 1, 0, 1])
        self.assertEqual(facts.relations, [((1, 2), None)])
        self.assertEqual(facts.domains, [Domain(0, 1)]*4)

    def test_mixed_relation_records_keep_pending_scope_and_order(self):
        facts = Facts()
        for _ in range(5):
            facts.atom(Domain(0, 3))
        facts.record_distinct((0, 1))
        facts.record_table(1, 2, ((0, 0), (1, 2)))
        facts.record_distinct((2, 3))
        before = tuple(facts.relations)
        tables, distinct, work = facts._select_relations({1}, 100, ((3, 4),))
        self.assertEqual(tables, [(1, 2, ((0, 0), (1, 2)))])
        self.assertEqual(distinct, [(0, 1), (2, 3), (3, 4)])
        self.assertEqual(tuple(facts.relations), before)
        for limit in range(25):
            atoms = {1}
            ts, ds, work = facts._select_relations(atoms, limit, ((3, 4),))
            self.assertLessEqual(work, limit)
            self.assertTrue(all(set(t[:2]) <= atoms for t in ts))
            self.assertTrue(all(set(d) <= atoms for d in ds))
        self.assertEqual(tuple(facts.relations), before)

    def test_relation_selection_independent_of_unrelated_history(self):
        facts = Facts()
        for _ in range(1004):
            facts.atom(Domain(0, 3))
        for i in range(4, 1004, 2):
            facts.record_table(i, i+1, ((0, 0),))
            facts.record_distinct((i, i+1))
        facts.record_table(0, 1, ((0, 0), (1, 2)))
        facts.record_distinct((1, 2))
        facts.record_table(2, 3, ((0, 0), (1, 1)))
        selected = {0}
        tables, distinct, work = facts._select_relations(selected, 50)
        self.assertEqual(selected, {0, 1, 2, 3})
        self.assertEqual([t[:2] for t in tables], [(0, 1), (2, 3)])
        self.assertEqual(distinct, [(1, 2)])
        self.assertLess(work, 50)
        for budget in range(15):
            atoms = {0}
            tables, distinct, work = facts._select_relations(atoms, budget)
            self.assertLessEqual(work, budget)
            self.assertTrue(all(x in atoms and y in atoms for x, y, _ in tables))
            self.assertTrue(all(set(v) <= atoms for v in distinct))
        plan = facts.plan([Entry(Row.make({0: 1}, 1, 1))], Policy(finite=True))
        self.assertFalse(plan.conflict)
        self.assertEqual(plan.narrowed[1].lo, 2)


if __name__ == "__main__":
    unittest.main()

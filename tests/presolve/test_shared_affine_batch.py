"""Shared intake and history invariants; no native solver required."""
import unittest
from itertools import product

from test_arithmetic import Domain, Row
from _presolve_test_target.affine_batch import prepare_batch, derive_guarded_rows
from _presolve_test_target.conservation import gated_conservation
from _presolve_test_target.demand_projection import project_demands
from _presolve_test_target.gated_product import inverse_product_bounds, conditional_product_bounds
from _presolve_test_target.planner import Entry, Facts


class SharedAffineBatchTests(unittest.TestCase):
    def setUp(self):
        self.ints = {0, 1, 2, 3}
        self.flags = {4}
        self.domains = [Domain(0, 3)] * 4 + [Domain(0, 1)]
        self.rows = [
            Entry(Row.make({0: 1, 1: 1}, 3, 3)),
            Entry(Row.make({0: 1, 2: -1}, 0, 0), hard=False, guard=(4, 1)),
            Entry(Row.make({1: 1, 3: -1}, 0, 0), hard=False, guard=(4, 1)),
            Entry(Row.make({2: 1}, 0, 0), hard=False, guard=(4, 0)),
            Entry(Row.make({3: 1}, 0, 0), hard=False, guard=(4, 0)),
        ]

    def test_shared_and_direct_consumers(self):
        batch, used = prepare_batch(self.rows, self.ints, self.flags, 30000)
        self.assertEqual(batch.copies, ((0, 2, (4, 1)), (1, 3, (4, 1))))
        self.assertLessEqual(used, 30000)
        batch.add_hard(self.rows[0].row)
        self.assertEqual(len(batch.hard), 1)
        self.assertEqual(prepare_batch(batch, self.ints, self.flags, 0), (batch, 0))
        direct, _ = gated_conservation(self.rows, self.ints, self.flags)
        shared, _ = gated_conservation(batch, self.ints, self.flags)
        self.assertEqual(direct, shared)
        self.assertEqual(len(shared), 1)
        batch.add_hard(shared[0])
        self.assertFalse(gated_conservation(batch, self.ints, self.flags)[0])
        rows = self.rows + [Entry(shared[0])]
        for fn in (project_demands, inverse_product_bounds, conditional_product_bounds):
            args = self.domains, self.ints, self.flags
            self.assertEqual(fn(rows, *args)[0], fn(batch, *args)[0])
        for world in product(range(4), range(4), range(4), range(4), range(2)):
            if all(e.row.holds(world) for e in self.rows
                   if e.hard or world[e.guard[0]] == e.guard[1]):
                self.assertTrue(shared[0].holds(world))

    def test_plan_and_scoped_overlay_are_pure(self):
        from test_presolve_gated_product import instance

        rows, cutoff, expected, domains, ints, flags = instance()
        rows.append(Entry(Row(cutoff.row.a, lo=cutoff.row.hi)))
        batch, _ = prepare_batch(rows, ints, flags, 30000)
        before = (tuple(batch.hard), dict(batch.ranges), batch.copies)
        scopes, _ = conditional_product_bounds(batch, domains, ints, flags)
        self.assertEqual(scopes, ((cutoff.row, (expected,)),))
        self.assertEqual((tuple(batch.hard), dict(batch.ranges), batch.copies), before)
        original = tuple(rows)
        hard, scopes, stats, counts = derive_guarded_rows(
            rows, domains, ints, flags, {}, work=800000,
        )
        self.assertEqual(tuple(rows), original)
        self.assertGreater(stats["affine_batch_work"], 0)
        self.assertTrue(all(r != expected for r, _ in hard))
        self.assertEqual(scopes, ((cutoff.row, (expected,)),))
        self.assertEqual(counts["conditional_product_cuts"], 1)

    def test_missing_complement_and_budget(self):
        for budget in range(25):
            batch, used = prepare_batch(self.rows, self.ints, self.flags, budget)
            self.assertLessEqual(used, budget)
            if batch is not None:
                self.assertEqual(len(batch.copies), 2)
        batch, _ = prepare_batch(self.rows[:-1], self.ints, self.flags, 30000)
        self.assertEqual(batch.copies, ((0, 2, (4, 1)),))
        self.assertFalse(gated_conservation(batch, self.ints, self.flags)[0])

    def test_committed_duplicates_do_not_grow_incidence(self):
        facts = Facts()
        x = facts.atom(Domain(0, 4))
        r = Row.make({x: 1}, hi=3)
        for _ in range(100):
            facts.record_committed(r)
        self.assertEqual(len(facts.rows), 1)
        self.assertEqual(facts.incidence[x], [0])
        self.assertEqual(facts.ask(r), "TRUE")


if __name__ == "__main__":
    unittest.main()

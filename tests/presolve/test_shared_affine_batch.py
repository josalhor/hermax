"""Shared intake and history invariants; no native solver required."""

import unittest
from itertools import product

from test_arithmetic import Domain, Row
from _presolve_test_target.guarded import (
    prepare_batch,
    derive_guarded_rows,
    gated_conservation,
    project_demands,
    product_bounds,
    ProjectionIndex,
    Budget,
    gate_form,
    gated_row,
)
from _presolve_test_target.planner import Entry, Facts


from functools import partial

inverse_product_bounds = product_bounds
conditional_product_bounds = partial(product_bounds, scoped=True)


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
        for fn in (project_demands, product_bounds):
            args = self.domains, self.ints, self.flags
            self.assertEqual(fn(rows, *args)[0], fn(batch, *args)[0])
        for world in product(range(4), range(4), range(4), range(4), range(2)):
            if all(
                e.row.holds(world) for e in self.rows if e.hard or world[e.guard[0]] == e.guard[1]
            ):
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
            rows,
            domains,
            ints,
            flags,
            {},
            work=800000,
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

    def test_normalization_and_factorization_are_exact(self):
        batch, _ = prepare_batch(self.rows, self.ints, self.flags, 30000)
        index = ProjectionIndex(batch, self.domains, self.ints, self.flags)
        budget = Budget(100)
        mapping = index.copies(budget)
        used = budget.work
        self.assertIs(index.copies(budget), mapping)
        self.assertEqual(budget.work, used)
        terms = ((2, 2), (3, 3))
        factors = index.factor(terms, complete=True)
        self.assertEqual(set(factors), {0, 1})
        self.assertIsNone(index.factor(terms + ((0, 1),), complete=True))
        self.assertEqual(index.factor(terms + ((0, 1),)), factors)
        for world in product(*(d.small(10) for d in self.domains)):
            if not all(
                e.row.holds(world) for e in self.rows if e.hard or world[e.guard[0]] == e.guard[1]
            ):
                continue
            actual = sum(a * world[i] for i, a in terms)
            expected = sum(
                world[i] * sum(a * (world[g] == active) for (g, active), a in ws.items())
                for i, ws in factors.items()
            )
            self.assertEqual(actual, expected)
        # Reusing a raw batch under different declared domains must not reuse
        # nonnegativity certificates from the first query.
        signed = [Domain(-3, 3)] * 4 + [Domain(0, 1)]
        other = ProjectionIndex(batch, signed, self.ints, self.flags)
        self.assertFalse(other.copies(Budget(100)))
        for gates in (((4, 0, 3),), ((4, 1, -2),), ((4, 0, 2), (4, 1, 5))):
            terms, constant = gate_form(gates)
            row = gated_row([(0, 1)], gates, lo=0, hi=1)
            for x, g in product(range(-4, 7), (0, 1)):
                w = (x, 0, 0, 0, g)
                value = sum(a * (g == active) for _, active, a in gates)
                self.assertEqual(value, constant + sum(a * w[i] for i, a in terms))
                self.assertEqual(row.holds(w), 0 <= x - value <= 1)

    def test_one_guard_index_supports_symbolic_cases_and_cuts(self):
        from _presolve_test_target.guarded import blocks_from_metadata
        from _presolve_test_target.engine import Engine
        from _presolve_test_target.guarded import Partitions

        batch, work = prepare_batch(self.rows + self.rows, self.ints, self.flags, 30000)
        self.assertTrue(batch.complete)
        self.assertEqual(len(batch.local.rows), 4)
        self.assertEqual(len(batch.copies), 2)
        cuts, _ = gated_conservation(batch, self.ints, self.flags)
        self.assertEqual(len(cuts), 1)
        eo = (((4, 0), (4, 1)),)
        blocks, stats = blocks_from_metadata(eo, batch.local, work=30000)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(
            {frozenset(b.variables) for b in blocks}, {frozenset((0, 2)), frozenset((1, 3))}
        )
        e = Engine(self.domains, graph=False)
        e.learn(self.rows[0].row)
        e.learn(Row.make({2: 1}, 2, 2))
        e.learn(Row.make({3: 1}, 1, 1))
        Partitions(e, blocks).run(30000, 6)
        self.assertFalse(e.conflict)
        self.assertEqual(tuple(e.d), tuple(Domain(v, v) for v in (2, 1, 2, 1, 1)))
        # Every compiled case contains the original local constraints.
        for b in blocks:
            for k, guard in enumerate(b.guards):
                definition, terms = b.cases[k]
                for x, y in product(range(4), repeat=2):
                    w = dict(zip(b.variables, (x, y)))
                    original = all(
                        r.holds(w) for r in batch.local.cases(guard) if all(i in w for i, _ in r.a)
                    )
                    self.assertEqual(
                        original,
                        all(
                            (lo is None or c * x + d * y >= lo)
                            and (hi is None or c * x + d * y <= hi)
                            for c, d, lo, hi in terms
                        ),
                    )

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

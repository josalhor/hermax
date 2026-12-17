"""Regression tests for shared batch intake and inference storage."""

from itertools import product
from random import Random
import unittest

from test_arithmetic import Domain, Row, Engine, eq
from _presolve_test_target.guarded import (
    prepare_batch,
    derive_guarded_rows,
    gated_conservation,
    ProjectionIndex,
    product_bounds,
)
from _presolve_test_target.guarded import GuardedIndex, GuardedBatch
from _presolve_test_target.planner import Entry, Facts
from test_presolve_gated_product import instance


from functools import partial

inverse_product_bounds = product_bounds
conditional_product_bounds = partial(product_bounds, scoped=True)


class SharedIntakeTests(unittest.TestCase):
    def test_guard_overlay_reuses_complete_intake(self):
        rows, _, _, domains, integers, booleans = instance()
        old = GuardedIndex()
        pending = GuardedBatch()
        batch, _ = prepare_batch(rows, integers, booleans, 30000, pending=pending)
        self.assertTrue(pending.complete)
        derived = Row.make({3: 1}, lo=1)
        batch.add_hard(derived)
        rows = rows + [Entry(derived)]
        select = lambda entries, work, pending=None: old.select(
            entries,
            lambda g: (),
            lambda l: None,
            work=work,
            pending=pending,
        )
        self.assertEqual(select(rows, 30000), select([], 30000, pending))
        for work in (0, 5, pending.work - 1):
            # Incomplete intake or smaller selection budget uses ordinary path.
            self.assertEqual(select(rows, work), select(rows, work, pending))
        partial = GuardedBatch()
        self.assertIsNone(prepare_batch(rows, integers, booleans, 1, pending=partial)[0])
        self.assertFalse(partial.complete)
        self.assertEqual(select(rows, 30000), select(rows, 30000, partial))
        self.assertEqual(old.rows, [])

    def test_product_structure_reuse_and_cutoff_isolation(self):
        for complement in (False, True):
            rows, cutoff, expected, domains, integers, booleans = instance(complement)
            rows.append(Entry(Row(cutoff.row.a, lo=cutoff.row.hi)))
            batch, _ = prepare_batch(rows, integers, booleans, 30000)
            index = ProjectionIndex(batch, domains, integers, booleans)
            args = batch, domains, integers, booleans
            direct, _ = inverse_product_bounds(*args, _index=index)
            self.assertFalse(direct)
            full, standalone_work = conditional_product_bounds(*args)
            before = (index.cursor, tuple(index.products), dict(batch.ranges))
            shared, shared_work = conditional_product_bounds(*args, _index=index)
            self.assertEqual(shared, full)
            self.assertEqual(shared, ((cutoff.row, (expected,)),))
            self.assertLess(shared_work, standalone_work)
            self.assertEqual(before, (index.cursor, tuple(index.products), dict(batch.ranges)))
            self.assertFalse(inverse_product_bounds(*args, _index=index)[0])
            # Adding a hard range changes the numeric query, not old structure.
            batch.add_hard(cutoff.row)
            inferred, _ = inverse_product_bounds(*args, _index=index)
            self.assertEqual(inferred, ((expected, "gated_product_upper"),))
            self.assertEqual(index.cursor, len(batch.hard))
            self.assertEqual(tuple(index.products), before[1])
            for work in range(50):
                q = ProjectionIndex(batch, domains, integers, booleans)
                _, used = inverse_product_bounds(*args, work=work, _index=q)
                self.assertLessEqual(used, work)
                actual, used = inverse_product_bounds(*args, _index=q)
                self.assertEqual(actual, inferred)

    def test_signed_conservation(self):
        for rhs, active in product((-2, 0, 2), (0, 1)):
            domains = [Domain(-2, 2)] * 4 + [Domain(0, 1)]
            rows = [
                Entry(eq({0: 1, 1: -1}, rhs)),
                Entry(eq({0: 1, 2: -1}, 0), hard=False, guard=(4, active)),
                Entry(eq({1: 1, 3: -1}, 0), hard=False, guard=(4, active)),
                Entry(eq({2: 1}, 0), hard=False, guard=(4, 1 - active)),
                Entry(eq({3: 1}, 0), hard=False, guard=(4, 1 - active)),
            ]
            inferred, used = gated_conservation(rows, set(range(4)), {4})
            self.assertEqual(len(inferred), 1)
            self.assertLessEqual(used, 30000)
            feasible = 0
            for w in product(*(d.small(10) for d in domains)):
                if all(e.row.holds(w) for e in rows if e.hard or w[e.guard[0]] == e.guard[1]):
                    feasible += 1
                    self.assertTrue(inferred[0].holds(w))
            self.assertGreater(feasible, 0)

    def test_trace_is_opt_in_and_row_storage_reuses_objects(self):
        domains = [Domain(0, 5)] * 2
        row = Row.make({0: 1, 1: 1}, hi=3)
        ordinary = Engine(iter(domains))
        traced = Engine(domains, trace=True)
        for e in (ordinary, traced):
            e.learn(row)
            self.assertIs(e.rows[row.a], row)
            e.learn(row)
            self.assertIs(e.rows[row.a], row)
            e.saturate()
        self.assertEqual(ordinary.d, traced.d)
        self.assertIsNone(ordinary.source)
        self.assertTrue(traced.source)
        self.assertFalse(hasattr(ordinary, "initial"))
        self.assertFalse(hasattr(ordinary, "original"))
        ordinary.learn(Row.make({}, lo=1))
        self.assertTrue(ordinary.conflict)
        self.assertIsNotNone(ordinary.conflict_reason)
        facts = Facts()
        for d in domains:
            facts.atom(d)
        facts.record_committed(row)
        self.assertIs(facts.ranges[row.a], row)
        facts._connected({100}, 20, 20)
        self.assertNotIn(100, facts.incidence)


class GeneralWitnessTests(unittest.TestCase):
    def test_disjoint_pack_and_admissibility(self):
        from _presolve_test_target.queries import WitnessBounds

        domains = [Domain(0, 3)] * 6
        rows = [Row.make({i: 1, i + 1: 1}, lo=2) for i in (0, 2, 4)]
        terms = tuple((i, 1) for i in range(6))
        query = WitnessBounds(domains)
        for k, row in enumerate(rows):
            query.add(row, k)
        self.assertTrue(query.implies_lower(terms, 6))
        self.assertEqual(query.bounds(terms)[0], 6)
        self.assertFalse(query.implies_lower(terms, 6, admissible=lambda k: k != 1))
        self.assertTrue(query.implies_lower(terms, 4, admissible=lambda k: k != 1))
        for budget in range(200):
            q = WitnessBounds(domains, budget=budget)
            for k, row in enumerate(rows):
                q.add(row, k)
            lower = q.lower_bound(terms)
            self.assertTrue(lower is None or lower <= 6)
            self.assertLessEqual(q.work, budget)

    def test_duplicate_coefficients_and_iterators(self):
        from _presolve_test_target.queries import WitnessBounds

        q = WitnessBounds([Domain(0, 3)])
        q.add(Row.make({0: 1}, lo=2))
        self.assertEqual(q.bounds(iter(((0, -3), (0, 4)))), (2, 3))
        self.assertEqual(q.bounds(((0, 2), (0, -2))), (0, 0))
        self.assertEqual(q.bounds({0: 2}), (4, 6))

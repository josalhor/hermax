"""Retained-witness inequality deletion: exact, solver-free equivalence checks."""
from itertools import product
from random import Random
import unittest

from test_arithmetic import ask, Domain, Row
from _presolve_test_target.queries import prune_inequalities
from _presolve_test_target.planner import Entry, Facts, Policy


def entry(a, lo=None, hi=None, **kwargs):
    return Entry(Row.make(a, lo, hi), **kwargs)


def prune(entries, domains, history=(), keep=None, budget=20000):
    return prune_inequalities(
        entries, [True] * len(entries) if keep is None else keep,
        history, domains, budget=budget,
    )[0]


class InequalityRedundancyTests(unittest.TestCase):
    def setUp(self):
        self.domains = [Domain(0, 5)] * 3
        self.a = entry({0: 1, 1: 1}, lo=3)
        self.b = entry({1: 1, 2: -1}, hi=0)
        self.target = entry({0: 1, 2: 1}, lo=3)

    def test_overlapping_witnesses_and_history(self):
        self.assertEqual(prune([self.a, self.b, self.target], self.domains),
                         (True, True, False))
        self.assertEqual(prune([self.target], self.domains, [self.a, self.b]),
                         (False,))

    def test_fractional_integer_rounding(self):
        a = entry({0: 2, 1: 1}, lo=3)
        b = entry({0: 1, 1: 1}, lo=2)
        self.assertEqual(prune([a, b], [Domain(0, 1)] * 2), (True, False))

    def test_scope_and_retained_witnesses(self):
        scoped = Entry(self.b.row, hard=False, guard=(3, 1))
        self.assertTrue(prune([self.a, scoped, self.target], self.domains)[2])
        self.assertTrue(prune([self.a, self.b, self.target], self.domains,
                              keep=[True, False, True])[2])
        self.assertEqual(prune([self.target] * 3, self.domains), (True, False, False))
        self.assertEqual(prune([self.a, self.b, self.target], self.domains, budget=0),
                         (True, True, True))
        native = Entry(self.target.row, label="native_deferred_pb")
        self.assertTrue(prune([self.a, self.b, native], self.domains)[2])

    def test_planner_integration_and_eager_policy(self):
        facts = Facts()
        for d in self.domains:
            facts.atom(d)
        rows = [self.a, self.b, self.target]
        policy = Policy(prune_inequalities=True)
        plan = facts.plan(rows, policy)
        self.assertEqual(plan.keep, (True, True, False))
        self.assertEqual(plan.stats["inequality_removed"], 1)
        self.assertFalse(plan.derived)
        self.assertEqual(facts.plan(rows, policy, eager=True).keep, (True,) * 3)
        facts.commit(plan)
        self.assertEqual(ask(facts, self.target.row), "TRUE")

    def test_exhaustive_random_equivalence(self):
        rng = Random(87)
        domains = [Domain(-2, 2)] * 4
        worlds = tuple(product(range(-2, 3), repeat=4))
        removed = 0
        for _ in range(250):
            rows = []
            for _ in range(7):
                a = {i: c for i in range(4) if (c := rng.randint(-3, 3))}
                b = rng.randint(-5, 5)
                rows.append(entry(a, lo=b) if rng.randrange(2) else entry(a, hi=b))
            mask = prune(rows, domains)
            removed += mask.count(False)
            for world in worlds:
                self.assertEqual(all(e.row.holds(world) for e in rows),
                                 all(e.row.holds(world) for e, take in zip(rows, mask) if take),
                                 (rows, mask, world))
        self.assertGreater(removed, 0)


if __name__ == "__main__":
    unittest.main()

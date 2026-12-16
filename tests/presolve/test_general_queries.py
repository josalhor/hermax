"""Exact general arithmetic queries and complementary guarded partitions."""
from itertools import product
from random import Random
from types import SimpleNamespace
import unittest

from test_arithmetic import Domain, Row, eq, assert_sound
from _presolve_test_target.partition import AnalysisPolicy, infer
from _presolve_test_target.guarded import GuardedIndex, valid_partition
from _presolve_test_target.partition import Block, PartitionEngine
from _presolve_test_target.queries import WitnessBounds, classify, interval_bounds


class GeneralQueryTests(unittest.TestCase):
    def test_witness_admissibility_and_budget(self):
        ds = [Domain(0, 5)] * 3
        a = Row.make({0: 1, 1: 1}, lo=3)
        b = Row.make({1: 1, 2: -1}, hi=0)
        terms = ((0, 1), (2, 1))
        q = WitnessBounds(ds)
        self.assertTrue(q.add(a, "a"))
        self.assertTrue(q.add(b, "b"))
        self.assertTrue(q.implies_lower(terms, 3))
        self.assertFalse(q.implies_lower(terms, 3, admissible=lambda t: t != "b"))
        self.assertFalse(q.implies_lower(terms, 3, admissible=lambda t: t != "a"))
        self.assertEqual(q.bounds(terms), (3, 10))
        for budget in range(50):
            q = WitnessBounds(ds, budget=budget)
            q.add(a)
            q.add(b)
            q.bounds(terms)
            self.assertLessEqual(q.work, budget)

    def test_random_query_certificates(self):
        rng = Random(765)
        worlds = list(product(range(-2, 3), repeat=3))
        for _ in range(100):
            q = WitnessBounds([Domain(-2, 2)] * 3)
            rows = [Row.make({i: rng.randrange(-3, 4) for i in range(3)},
                             lo=rng.randrange(-4, 5)) for _ in range(5)]
            for j, r in enumerate(rows):
                q.add(r, j)
            terms = tuple((i, rng.choice((-2, -1, 1, 2))) for i in range(3))
            for exclude in (None, 0, 1):
                lo, hi = q.bounds(terms, admissible=lambda j: j != exclude)
                for w in worlds:
                    if all(j == exclude or r.holds(w) for j, r in enumerate(rows)):
                        v = sum(a*w[i] for i, a in terms)
                        self.assertTrue(lo is None or lo <= v)
                        self.assertTrue(hi is None or v <= hi)

    def test_interval_queries(self):
        r = Row.make({0: 1, 1: -1}, hi=0)
        ds = [Domain(0, 3)] * 2
        self.assertEqual(classify(r, *interval_bounds(r.a, ds)), "UNKNOWN")
        self.assertEqual(classify(r, *interval_bounds(r.a, ds, r)), "TRUE")


class ComplementaryPartitionTests(unittest.TestCase):
    def test_selection_and_inference_without_native_exact_one(self):
        index = GuardedIndex()
        index.record((2, 1), eq({0: 1, 1: -1}, 0))
        off = SimpleNamespace(guard=(2, 0), hard=False, row=eq({1: 1}, 0))
        hard = SimpleNamespace(guard=None, hard=True, row=eq({1: 1}, 2))
        select = lambda entries, work: index.select(entries, lambda g: (), lambda l: None, work=work)
        self.assertFalse(select([hard], 1000).groups)
        s = select([off, hard], 1000)
        self.assertEqual(s.groups, (((2, 0), (2, 1)),))
        self.assertEqual(len(index.rows), 1)
        ds = [Domain(1, 5), Domain(0, 5), Domain(0, 1)]
        out = infer(ds, [hard.row], eos=s.groups, guarded=s.rows,
                    policy=AnalysisPolicy(cover=False, lattice=False))
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[0].lo, 2)
        self.assertEqual(out.domains[0].hi, 2)
        self.assertEqual(out.domains[2].lo, 1)
        for work in range(40):
            selected = select([off, hard], work)
            self.assertLessEqual(selected.work, work)
            if selected.groups:
                self.assertEqual(len(selected.rows), 2)
        self.assertFalse(valid_partition(((2, 0), (2, 0))))
        self.assertFalse(valid_partition(((2, 0), (2, 1), (3, 1))))

    def test_both_polarities_and_fixed_guards(self):
        guards = ((2, 0), (2, 1))
        cases = ((eq({0: 2, 1: -1}, -1),), (eq({0: 1, 1: 1}, 1),))
        block = Block((0, 1), guards, cases)
        rng = Random(18)
        for _ in range(80):
            ds = [Domain(-2, 2), Domain(-3, 3), rng.choice(
                (Domain(0, 1), Domain(0, 0), Domain(1, 1)))]
            rows = [Row.make({0: rng.choice((-2, -1, 1, 2)), 1: 1},
                             lo=rng.randrange(-4, 5))]
            good = [w for w in product(*(d.small(20) for d in ds))
                    if all(r.holds(w) for r in rows)
                    and all(r.holds(w) for r in cases[w[2]])]
            for budget in (0, 19, 10000):
                result = PartitionEngine(ds, rows, [block], work=budget).run()
                assert_sound(self, result.domains, result.conflict, good)
                self.assertLessEqual(result.stats["work"], budget)

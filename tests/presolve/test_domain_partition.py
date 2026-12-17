"""Exact domain restrictions and common partition propagation."""

from itertools import product
from random import Random
import unittest

from test_arithmetic import Block, infer, partition_run, Domain, eq, worlds, assert_sound
from _presolve_test_target.guarded import AnalysisPolicy
from _presolve_test_target.guarded import GuardedRow


class DomainPartitionTests(unittest.TestCase):
    def test_exact_lattice_intersection(self):
        for step, residue, period, target in product(range(1, 6), range(5), range(1, 6), range(5)):
            values = tuple(v for v in range(-12, 13) if v % step == residue % step)
            d = Domain(values[0], values[-1], step=step)
            for support in (None, (-10, -5, 0, 3, 10)):
                q = d.intersect(-10, 10, vals=support, step=period, residue=target)
                expected = tuple(
                    v
                    for v in values
                    if -10 <= v <= 10
                    and v % period == target % period
                    and (support is None or v in support)
                )
                actual = () if q is None else tuple(v for v in range(-12, 13) if q.contains(v))
                self.assertEqual(actual, expected)
                if q is not None:
                    self.assertEqual(q.size, len(expected))

    def test_sparse_support_never_reintroduces_values(self):
        d = Domain.finite((-8, -2, 0, 4, 10))
        l = d.progression()
        q = l.intersect(step=3, residue=1, vals=(-8, -2, 1, 4, 7, 10))
        self.assertEqual(q.small_domain().small(20), (-8, -2, 4, 10))
        big = Domain(0, 10**12, step=4)
        self.assertEqual(big.intersect(step=6, residue=2).step, 12)
        self.assertEqual(big.small_domain(5), Domain(0, 10**12))

    def test_partition_engines_sound_with_sparse_domains(self):
        rng = Random(107)
        guards = ((2, 1), (3, 0))
        for _ in range(100):
            ds = [Domain.finite(rng.sample(range(-3, 4), rng.randrange(1, 8))) for _ in range(2)]
            ds += [Domain(0, 1)] * 2
            cases = tuple(
                (eq({0: rng.choice((-2, -1, 1, 2)), 1: -1}, rng.randrange(-2, 3)),) for _ in guards
            )
            block = Block((0, 1), guards, cases)
            rows = [eq({0: 1, 1: 1}, rng.randrange(-4, 5))]
            good = [
                w
                for w in worlds(ds)
                if sum(w[i] == v for i, v in guards) == 1
                and all(r.holds(w) for r in rows)
                and all(
                    r.holds(w) for (i, v), case in zip(guards, cases) if w[i] == v for r in case
                )
            ]
            for cap in (0, 17, 10000):
                result = partition_run(ds, rows, [block], cap)
                assert_sound(self, result.domains, result.conflict, good)
                self.assertLessEqual(result.stats["work"], cap)
                result = infer(
                    ds,
                    rows,
                    eos=[guards],
                    guarded=[GuardedRow((g,), c[0]) for g, c in zip(guards, cases)],
                    policy=AnalysisPolicy(work=cap, cover=False, lattice=False),
                )
                assert_sound(self, result.domains, result.conflict, good)


if __name__ == "__main__":
    unittest.main()

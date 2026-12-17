"""Bounded cross-strategy inference: actual deductions and soundness."""

import unittest
from itertools import product
from random import Random

from test_arithmetic import (
    Block,
    infer,
    partition_run,
    partition_state,
    Domain,
    Engine,
    Row,
    eq,
    assert_sound,
)
from _presolve_test_target.guarded import AnalysisPolicy
from _presolve_test_target.guarded import Segment, affine_line, Result
from _presolve_test_target.guarded import GuardedRow
from _presolve_test_target.planner import Entry, Facts, Policy


def gate(x, y, b):
    return (
        GuardedRow(((b, 0),), eq({y: 1}, 0)),
        GuardedRow(((b, 1),), eq({x: 1, y: -1}, 0)),
    )


class CooperativeTests(unittest.TestCase):
    def test_conditional_precedence_cycle_and_active_bounds(self):
        ds = [Domain(0, 20)] * 3 + [Domain(0, 1)]
        rows = (Row.make({0: 1, 1: -1}, hi=-2), Row.make({1: 1, 2: -1}, hi=-3))
        bad = GuardedRow(((3, 1),), Row.make({2: 1, 0: -1}, hi=-1))
        out = infer(ds, rows, guarded=(bad,), policy=AnalysisPolicy(cover=False, lattice=False))
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[3], Domain(0, 0))
        active = GuardedRow(((3, 0),), Row.make({0: 1, 1: -1}, hi=-7))
        out = infer(
            ds, rows, guarded=(bad, active), policy=AnalysisPolicy(cover=False, lattice=False)
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[3], Domain(0, 0))
        self.assertEqual(out.domains[2].lo, 10)

    def test_random_conditional_graph_soundness(self):
        from _presolve_test_target.guarded import conditional_graph, GuardedIndex
        from _presolve_test_target.kernels import Budget

        rng = Random(809)
        ds = [Domain(-2, 2)] * 3 + [Domain(0, 1)] * 2
        worlds = tuple(product(range(-2, 3), range(-2, 3), range(-2, 3), range(2), range(2)))

        def row():
            i, j = rng.sample(range(3), 2)
            return Row.make({i: 1, j: -1}, hi=rng.randrange(-3, 4))

        for _ in range(200):
            rows = [row() for j in range(rng.randrange(4))]
            guarded = [
                GuardedRow(((rng.randrange(3, 5), rng.randrange(2)),), row())
                for j in range(rng.randrange(1, 7))
            ]
            good = [
                w
                for w in worlds
                if all(r.holds(w) for r in rows)
                and all(g.row.holds(w) for g in guarded if w[g.guards[0][0]] == g.guards[0][1])
            ]
            for work in (0, 10, 50, 250, 10000):
                meter = Budget(work)
                engine = Engine(ds, graph=False)
                for r in rows:
                    engine.learn(r)
                conditional_graph(engine, GuardedIndex.from_rows(guarded, meter), meter)
                assert_sound(self, engine.d, engine.conflict, good)
                self.assertLessEqual(meter.work, work)

    def test_shared_partition_state_and_deterministic_budget(self):
        from _presolve_test_target.guarded import infer as infer_engine

        ds = [Domain(1, 5), Domain(0, 5), Domain(0, 1), Domain(0, 1), Domain(4, 4), Domain(0, 4)]
        rows = (eq({1: 1}, 2),)
        guards = gate(0, 1, 2) + gate(4, 5, 3)
        eos = (((2, 0), (2, 1)), ((3, 0), (3, 1)))
        for work in (0, 10, 50, 100, 300, 1000, 10000):

            def run():
                e = Engine(ds, graph=False)
                e.learn(rows[0])
                e.add_table(2, 3, ((0, 0), (1, 1)))
                e.saturate()
                state = e.d
                result = infer_engine(
                    e,
                    eos=eos,
                    guarded=guards,
                    policy=AnalysisPolicy(cover=False, lattice=False, work=work),
                )
                self.assertIs(e.d, state)
                self.assertEqual(tuple(e.d), result.domains)
                self.assertEqual(result.conflict, e.conflict)
                self.assertLessEqual(result.stats["work"], work)
                self.assertEqual(e.limit, 400000)
                return result

            a, b = run(), run()
            self.assertEqual(a, b)
            if work == 10000:
                self.assertFalse(a.conflict)
                self.assertEqual(a.domains[5], Domain(4, 4))

    def test_resume_reuses_only_monotone_private_state(self):
        ds = [Domain(-4, 4), Domain(-4, 4), Domain(0, 1)]
        block = Block((0, 1), ((2, 0), (2, 1)), ((eq({0: 1, 1: -1}, 0),), (eq({0: 1, 1: 1}, 0),)))
        rows = (eq({0: 1, 1: 1}, 0),)
        for initial in (0, 6, 20, 10000):
            partition = partition_state(ds, rows, (block,), initial)
            partition.run(initial, 6)
            narrowed = list(partition.engine.d)
            narrowed[0] = narrowed[0].intersect(1, 4)
            self.assertIsNotNone(narrowed[0])
            refined = tuple(narrowed)
            expected = [
                (x, y, b)
                for x, y, b in product(range(1, 5), range(-4, 5), (0, 1))
                if x + y == 0 and (x == y if b == 0 else x == -y)
            ]
            partition.engine.set_domain(0, 1, 4)
            warm_stats = partition.run(10000, 6)
            warm = Result(tuple(partition.engine.d), partition.engine.conflict, warm_stats)
            cold = partition_run(refined, rows, (block,), 10000)
            assert_sound(self, warm.domains, warm.conflict, expected)
            self.assertEqual(warm.domains, cold.domains)
            self.assertEqual(warm.domains[2], Domain(1, 1))
            self.assertLessEqual(warm.stats["work"], cold.stats["work"])
        self.assertLess(warm.stats["work"], cold.stats["work"])
        self.assertEqual(ds, [Domain(-4, 4), Domain(-4, 4), Domain(0, 1)])

    def test_empty_correlated_contribution_is_conflict(self):
        from _presolve_test_target.kernels import Activity, residuals

        ds = [Domain(0, 10)] * 3
        row = Row.make({0: 1, 1: 1, 2: 1}, hi=100)
        activity = Activity(row)
        activity.add((0, 1), None, 1, 0)
        self.assertIsNone(residuals(row, activity.complete(ds)))
        with self.assertRaises(ValueError):
            activity.add((1, 2), None, 0, 2)

    def test_mixed_correlated_activity_fixes_guard(self):
        # x+y is 10 or 11; u+v=5 is known only through a finite table.
        # Neither block alone fixes the selector in the wide shared row.
        ds = [Domain(0, 11)] * 2 + [Domain(0, 5)] * 2 + [Domain(0, 1)]
        rows = [eq({0: 1, 1: 1, 2: 1, 3: 1}, 16)]
        guards = (
            GuardedRow(((4, 0),), eq({0: 1, 1: 1}, 10)),
            GuardedRow(((4, 1),), eq({0: 1, 1: 1}, 11)),
        )
        eos = (((4, 0), (4, 1)),)
        e = Engine(ds, graph=False)
        e.add_table(2, 3, ((i, 5 - i) for i in range(6)))
        e.learn(rows[0])
        e.saturate()
        self.assertEqual(e.d[4], Domain(0, 1))
        cold = infer(
            e.d, rows, eos=eos, guarded=guards, policy=AnalysisPolicy(cover=False, lattice=False)
        )
        self.assertEqual(cold.domains[4], Domain(0, 1))
        out = infer(
            e.d,
            rows,
            eos=eos,
            guarded=guards,
            engine=e,
            policy=AnalysisPolicy(cover=False, lattice=False),
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[4], Domain(1, 1))

    def test_partition_and_language_joint_activity(self):
        from _presolve_test_target.kernels import Language

        n = 6
        ds = [Domain(0, 11)] * 2 + [Domain(0, 1)] * n + [Domain(0, 1)]
        guards = (
            GuardedRow(((n + 2, 0),), eq({0: 1, 1: 1}, 10)),
            GuardedRow(((n + 2, 1),), eq({0: 1, 1: 1}, 11)),
        )
        row = eq({i: 1 for i in range(n + 2)}, 14)
        layers = tuple(
            tuple((q, v, q + v) for q in range(n + 1) for v in (0, 1) if q + v <= n)
            for _ in range(n)
        )
        spec = Language(layers, 0, frozenset({3}))
        for work in (0, 50, 500, 5000):
            e = Engine(ds, graph=False)
            e.add_relation(tuple(range(2, n + 2)), spec)
            e.learn(row)
            e.saturate()
            self.assertEqual(e.d[-1], Domain(0, 1))
            out = infer(
                e.d,
                (row,),
                eos=(((n + 2, 0), (n + 2, 1)),),
                guarded=guards,
                engine=e,
                policy=AnalysisPolicy(cover=False, lattice=False, work=work),
            )
            good = [
                w
                for w in product(range(12), range(12), *([range(2)] * (n + 1)))
                if sum(w[2:-1]) == 3 and sum(w[:-1]) == 14 and sum(w[:2]) == 10 + w[-1]
            ]
            assert_sound(self, out.domains, out.conflict, good)
            self.assertLessEqual(out.stats["work"], work)
            if work == 5000:
                self.assertEqual(out.domains[-1], Domain(1, 1))

    def test_partition_table_and_assignment_joint_activity(self):
        # The guard chooses x+y=10 or 11. The table sum is 5, while three
        # distinct variables on 0..3 have sum <= 6. A total of 22 forces
        # the second branch. None of the individual blocks suffices.
        ds = [Domain(0, 11)] * 2 + [Domain(0, 5)] * 2 + [Domain(0, 3)] * 3 + [Domain(0, 1)]
        rows = [eq({i: 1 for i in range(7)}, 22)]
        guards = (
            GuardedRow(((7, 0),), eq({0: 1, 1: 1}, 10)),
            GuardedRow(((7, 1),), eq({0: 1, 1: 1}, 11)),
        )
        eos = (((7, 0), (7, 1)),)
        e = Engine(ds, graph=False)
        e.add_table(2, 3, ((i, 5 - i) for i in range(6)))
        e.add_distinct((4, 5, 6))
        e.learn(rows[0])
        e.saturate()
        self.assertFalse(e.conflict)
        self.assertEqual(e.d[7], Domain(0, 1))
        out = infer(
            e.d,
            rows,
            eos=eos,
            guarded=guards,
            engine=e,
            policy=AnalysisPolicy(cover=False, lattice=False),
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[7], Domain(1, 1))

    def test_mixed_activity_sound_under_overlap_and_budget_exhaustion(self):
        rng = Random(1977)
        ds = [Domain(0, 2)] * 5 + [Domain(0, 1)]
        for _ in range(90):
            table_members = rng.choice(((2, 3), (0, 2), (2, 4)))
            distinct = rng.choice(((0, 2, 4), (2, 3, 4)))
            table = tuple(rng.sample(list(product(range(3), repeat=2)), rng.randrange(1, 10)))
            guards = tuple(
                GuardedRow(((5, b),), eq({0: 1, 1: rng.choice((-1, 1))}, rng.randrange(-2, 5)))
                for b in (0, 1)
            )
            row = eq({i: rng.choice((-2, -1, 1, 2)) for i in range(5)}, rng.randrange(-7, 8))
            worlds = [
                w
                for w in product(range(3), range(3), range(3), range(3), range(3), (0, 1))
                if tuple(w[i] for i in table_members) in table
                and len({w[i] for i in distinct}) == len(distinct)
                and guards[w[5]].row.holds(w)
                and row.holds(w)
            ]
            for work in (0, 50, 500, 5000):
                e = Engine(ds, graph=False)
                e.add_table(*table_members, table)
                e.add_distinct(distinct)
                e.learn(row)
                e.saturate()
                assert_sound(self, e.d, e.conflict, worlds)
                if e.conflict:
                    continue
                out = infer(
                    e.d,
                    (row,),
                    eos=(((5, 0), (5, 1)),),
                    guarded=guards,
                    engine=e,
                    policy=AnalysisPolicy(cover=False, lattice=False, work=work),
                )
                assert_sound(self, out.domains, out.conflict, worlds)
                self.assertLessEqual(out.stats["work"], work)

    def test_partition_to_table_to_another_partition(self):
        # y = b*x, y=2 forces b. The exact table sets c=b; c selects
        # the second copy. No arithmetic-only or partition-only pass knows both.
        ds = [Domain(1, 5), Domain(0, 5), Domain(0, 1), Domain(0, 1), Domain(4, 4), Domain(0, 4)]
        rows = [eq({1: 1}, 2)]
        guards = gate(0, 1, 2) + gate(4, 5, 3)
        eos = (((2, 0), (2, 1)), ((3, 0), (3, 1)))
        e = Engine(ds, graph=False)
        e.learn(rows[0])
        e.add_table(2, 3, ((0, 0), (1, 1)))
        e.saturate()
        self.assertEqual(e.d[5].size, 5)
        baseline = infer(
            e.d,
            rows,
            eos=eos,
            guarded=guards,
            policy=AnalysisPolicy(cover=False, lattice=False, cooperation_rounds=1),
        )
        self.assertEqual(baseline.domains[5].size, 5)
        out = infer(
            e.d,
            rows,
            eos=eos,
            guarded=guards,
            engine=e,
            policy=AnalysisPolicy(cover=False, lattice=False, work=10000),
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[0].lo, 2)
        self.assertEqual(out.domains[3].lo, 1)
        self.assertEqual(out.domains[5].lo, 4)
        self.assertEqual(out.domains[5].hi, 4)
        self.assertGreaterEqual(out.stats["partition_passes"], 2)
        self.assertLessEqual(out.stats["work"], 10000)
        # Exercise the actual planner, including preservation of metadata until
        # commit; it must consume the same relation and feedback.
        facts = Facts()
        for d in ds:
            facts.atom(d)
        facts.record_table(2, 3, ((0, 0), (1, 1)))
        pending = [Entry(r) for r in rows] + [
            Entry(g.row, hard=False, guard=g.guards[0]) for g in guards
        ]
        plan = facts.plan(
            pending,
            Policy(guarded_partitions=True, finite=True),
            exact_one_groups=eos,
            guarded_rows=guards,
        )
        self.assertFalse(plan.conflict)
        self.assertEqual(plan.narrowed[5].lo, 4)
        self.assertEqual(facts.domains[5], ds[5])
        self.assertEqual(len(plan.keep), len(pending))

    def test_huge_progressions_eliminate_an_entire_case(self):
        n = 10**12
        # x even, y odd. Guard off -> y=x, on -> y=x+1.
        ds = [Domain(0, n), Domain(0, n), Domain(0, n // 2), Domain(0, n // 2), Domain(0, 1)]
        rows = [eq({0: 1, 2: -2}, 0), eq({1: 1, 3: -2}, 1)]
        guards = (
            GuardedRow(((4, 0),), eq({0: 1, 1: -1}, 0)),
            GuardedRow(((4, 1),), eq({0: 1, 1: -1}, -1)),
        )
        eos = (((4, 0), (4, 1)),)
        kwargs = dict(eos=eos, guarded=guards)
        old = infer(
            ds, rows, **kwargs, policy=AnalysisPolicy(cover=False, lattice=False, work=5000)
        )
        self.assertEqual(old.domains[4].size, 2)
        out = infer(ds, rows, **kwargs, policy=AnalysisPolicy(cover=False, lattice=True, work=5000))
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[4], Domain(1, 1))
        self.assertEqual(out.domains[0].step, 2)
        self.assertEqual(out.domains[1].step, 2)
        self.assertGreater(out.stats["partition_progression_restrictions"], 0)
        self.assertLessEqual(out.stats["work"], 5000)

    def test_affine_union_shares_progression_across_engines(self):
        n = 10**12
        # Both cases make y even, without any unconditional equation for y.
        # The lattice engine transfers parity to z through y=z. A second
        # partition then eliminates its odd branch. No span enumeration.
        ds = [
            Domain(0, n),
            Domain(0, 2 * n + 2),
            Domain(0, 2 * n + 2),
            Domain(0, 2 * n + 3),
            Domain(0, 1),
            Domain(0, 1),
        ]
        rows = [eq({1: 1, 2: -1}, 0)]
        guards = (
            GuardedRow(((4, 0),), eq({0: 2, 1: -1}, 0)),
            GuardedRow(((4, 1),), eq({0: 2, 1: -1}, -2)),
            GuardedRow(((5, 0),), eq({2: 1, 3: -1}, 0)),
            GuardedRow(((5, 1),), eq({2: 1, 3: -1}, -1)),
        )
        # The output is even, but its parity is not encoded by another row.
        ds[3] = Domain(0, 2 * n + 2, step=2)
        eos = (((4, 0), (4, 1)), ((5, 0), (5, 1)))
        out = infer(
            ds, rows, eos=eos, guarded=guards, policy=AnalysisPolicy(cover=False, work=10000)
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[1].step, 2)
        self.assertEqual(out.domains[2].step, 2)
        self.assertEqual(out.domains[5], Domain(0, 0))
        self.assertGreater(out.stats["partition_progressions_shared"], 0)
        self.assertLessEqual(out.stats["work"], 10000)

        # A mixed-residue union must not claim parity.
        mixed = (guards[0], GuardedRow(((4, 1),), eq({0: 2, 1: -1}, -1)))
        out = infer(
            ds[:2] + [Domain(0, 1)],
            (),
            eos=(((2, 0), (2, 1)),),
            guarded=tuple(GuardedRow(((2, i),), g.row) for i, g in enumerate(mixed)),
            policy=AnalysisPolicy(cover=False, work=10000),
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[1].step, 1)

    def test_progression_case_kernel_matches_bruteforce(self):
        for a, b, m, n, r, t in product(
            range(-2, 3), range(-1, 2), range(1, 4), range(1, 4), range(3), range(3)
        ):
            x = Domain(-12, 12).intersect(step=m, residue=r)
            y = Domain(-40, 40).intersect(step=n, residue=t)
            s = Segment(0, (1, 0), (a, b), Domain(-5, 5))
            good = [i for i in range(-5, 6) if x.contains(i) and y.contains(a * i + b)]
            result = s.restrict_progressions(x, y)
            self.assertEqual([] if result is None else list(result.rank.small(100)), good)
            if result is not None:
                clipped = result.restrict(1, 0, -2, 3)
                self.assertEqual(
                    [] if clipped is None else list(clipped.rank.small(100)),
                    [v for v in good if -2 <= v <= 3],
                )

    def test_integer_parameterization_matches_brute_force(self):
        for c, d, rhs in product(range(-4, 5), (-4, -3, -2, -1, 1, 2, 3, 4), range(-5, 6)):
            dx, dy = Domain(-5, 5), Domain(-7, 7)
            expected = {
                (x, y) for x, y in product(dx.small(20), dy.small(20)) if c * x + d * y == rhs
            }
            line = affine_line(c, d, rhs, dx)
            s = None if line is None else Segment(0, *line).restrict(0, 1, dy.lo, dy.hi)
            actual = (
                set()
                if s is None
                else {(s.x[0] * t + s.x[1], s.y[0] * t + s.y[1]) for t in s.rank.small(20)}
            )
            self.assertEqual(actual, expected)

    def test_nonintegral_affine_branches_share_modular_facts(self):
        # Both branches imply that x is a multiple of 3; neither branch
        # can be written as an integer-slope affine function of the other.
        n = 10**12
        ds = [Domain(0, n), Domain(0, n), Domain(0, 1), Domain(0, n), Domain(0, 1)]
        guarded = (
            GuardedRow(((2, 0),), eq({0: 2, 1: -3}, 0)),
            GuardedRow(((2, 1),), eq({0: 2, 1: -3}, 6)),
            GuardedRow(((4, 0),), eq({0: 1, 3: -1}, 0)),
            GuardedRow(((4, 1),), eq({0: 1, 3: -1}, 1)),
        )
        ds[3] = Domain(0, 3 * (n // 3), step=3)
        out = infer(
            ds,
            (),
            eos=(((2, 0), (2, 1)), ((4, 0), (4, 1))),
            guarded=guarded,
            policy=AnalysisPolicy(cover=False, work=10000),
        )
        self.assertFalse(out.conflict)
        self.assertEqual(out.domains[0].step, 3)
        self.assertEqual(out.domains[4], Domain(0, 0))
        self.assertLessEqual(out.stats["work"], 10000)

    def test_random_cooperation_and_budget(self):
        rng = Random(231)
        for _ in range(120):
            ds = [Domain(-2, 2)] * 3 + [Domain(0, 1)]
            rows = [eq({0: 1, 2: rng.choice((-2, -1, 1, 2))}, rng.randrange(-2, 3))]
            guards = (
                GuardedRow(
                    ((3, 0),), eq({0: rng.choice((-2, -1, 1, 2)), 1: -1}, rng.randrange(-2, 3))
                ),
                GuardedRow(
                    ((3, 1),), eq({0: rng.choice((-2, -1, 1, 2)), 1: -1}, rng.randrange(-2, 3))
                ),
            )
            good = [
                w
                for w in product(range(-2, 3), range(-2, 3), range(-2, 3), (0, 1))
                if all(r.holds(w) for r in rows) and guards[w[3]].row.holds(w)
            ]
            for work in (0, 20, 100, 1000, 5000):
                result = infer(
                    ds,
                    rows,
                    eos=(((3, 0), (3, 1)),),
                    guarded=guards,
                    policy=AnalysisPolicy(work=work, cover=False),
                )
                assert_sound(self, result.domains, result.conflict, good)
                self.assertLessEqual(result.stats["work"], work)
                self.assertLessEqual(result.stats.get("cooperation_rounds", 0), 3)

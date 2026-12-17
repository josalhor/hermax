"""Small deterministic, solver-free tests of the shipped presolve implementation.

Run from a checkout: python -m unittest discover -s tests/presolve -q
Also works from cibuildwheel's copied tests against the installed package.
"""

from fractions import Fraction
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from itertools import product
from pathlib import Path
import random
import sys
import unittest

# Load the pure subpackage without importing the native model/solver facade.
source = Path(__file__).resolve().parents[2] / "hermax" / "model" / "compilation" / "presolve"
if not source.is_dir():
    source = (
        Path(next(iter(find_spec("hermax").submodule_search_locations)))
        / "model"
        / "compilation"
        / "presolve"
    )
spec = spec_from_file_location(
    "_presolve_test_target", source / "__init__.py", submodule_search_locations=[str(source)]
)
package = module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)

from _presolve_test_target.guarded import AnalysisPolicy, GuardedRow, infer as infer_engine, Result
from _presolve_test_target.engine import Domain, Engine, Exhausted, Row, ceildiv
from _presolve_test_target.queries import project_equalities
from _presolve_test_target.guarded import Block as CompiledBlock, Partitions, affine_case
from _presolve_test_target.queries import WitnessBounds


def Block(variables, guards, cases):
    return CompiledBlock(variables, guards, tuple(affine_case(rs, *variables) for rs in cases))


def partition_state(domains, rows, blocks, work):
    e = Engine(domains, graph=False, work=work)
    for row in rows:
        e.learn(row)
    return Partitions(e, blocks)


def partition_run(domains, rows, blocks, work):
    p = partition_state(domains, rows, blocks, work)
    stats = p.run(work, 6)
    return Result(tuple(p.engine.d), p.engine.conflict, stats)


def infer(domains, rows, *, policy=AnalysisPolicy(), engine=None, **kwargs):
    if engine is None:
        engine = Engine(domains, graph=False, progressions=policy.lattice)
        for row in rows:
            engine.learn(row)
    return infer_engine(engine, policy=policy, **kwargs)


def eq(a, b):
    return Row.make(a, b, b)


def worlds(domains):
    return product(*(d.vals if d.vals is not None else range(d.lo, d.hi + 1) for d in domains))


def assert_sound(test, domains, conflict, solutions):
    test.assertFalse(conflict and bool(solutions))
    for solution in solutions:
        test.assertTrue(all(d.contains(x) for d, x in zip(domains, solution)), (domains, solution))


class ArithmeticTests(unittest.TestCase):
    def test_replay_cache_keeps_budget_and_result_validity_separate(self):
        from _presolve_test_target.kernels import ReplayCache, Budget

        c = ReplayCache(2)
        b = Budget(10)
        b.tick(7)
        c.save("a", None, b, 0)
        b.work = 0
        self.assertIsNone(c.replay("a", b, lambda value: False))
        self.assertEqual(b.work, 0)
        b.limit = 6
        self.assertIsNone(c.replay("a", b))
        self.assertEqual(b.work, 0)
        self.assertFalse(b.exhausted)
        b.limit = 7
        self.assertEqual(c.replay("a", b), (None, 7))
        self.assertEqual(b.work, 7)
        c.save("b", (), b, 7)
        c.save("c", False, b, 7)
        self.assertNotIn("a", c)
        self.assertEqual(c.replay("c", b), (False, 0))

    def test_local_visit_does_not_cache_partial_or_changed_operations(self):
        from _presolve_test_target.domains import Propagation

        p = Propagation([Domain(0, 4), Domain(0, 4)], 100, False)
        calls = []

        def check():
            p.tick(3)
            calls.append(tuple(p.d))
            if len(calls) == 1:
                return False
            if len(calls) == 2:
                p.set_domain(0, 1, 3)

        for _ in range(4):
            p.visit(check, 0, (0,))
        self.assertEqual(len(calls), 3)
        p.set_domain(1, 2, 2)
        p.visit(check, 0, (0,))
        self.assertEqual(len(calls), 3)
        p.set_domain(0, 2, 2)
        p.visit(check, 0, (0,))
        self.assertEqual(len(calls), 4)
        p.visit(check, 1, (0,))
        self.assertEqual(len(calls), 5)
        self.assertEqual(p.work, 21)

    def test_table_template_sharing_is_local_and_exact(self):
        e = Engine([Domain(0, 2)] * 6, graph=False, algebra=False)
        tuples = ((0, 1), (1, 2), (2, 0), (2, 2))
        e.add_relation((0, 1), tuples)
        e.add_relation((2, 3), tuples)
        e.add_relation((4, 5), tuples)
        e.saturate()
        self.assertGreaterEqual(e.stats["table_template_hits"], 2)
        e.set_domain(0, 0, 0)
        e.saturate()
        self.assertEqual(e.d[1].lo, e.d[1].hi)
        self.assertEqual(e.d[1].lo, 1)
        self.assertEqual(e.d[2:], [Domain(0, 2)] * 4)
        e._restrict_table(1, ((1, 2),), "test refinement")
        e.saturate()
        self.assertEqual([d.lo for d in e.d[2:4]], [1, 2])
        self.assertEqual(e.d[4:], [Domain(0, 2)] * 2)

    def test_repeated_table_shapes_and_resume_are_sound(self):
        rng = random.Random(902)
        for _ in range(120):
            ds = [Domain.finite(rng.sample(range(3), rng.randrange(1, 4))) for _ in range(4)]
            table = tuple(rng.sample(list(product(range(3), repeat=2)), rng.randrange(1, 10)))
            relations = [((0, 1), table), ((2, 3), table), ((1, 2), table)]
            rows = [Row.make({0: 1, 3: -1}, hi=rng.randrange(-1, 3))]
            good = [
                w
                for w in worlds(ds)
                if all(r.holds(w) for r in rows)
                and all(tuple(w[i] for i in v) in p for v, p in relations)
            ]
            for work in (0, 15, 80, 5000):
                e = Engine(ds, graph=False, algebra=False, work=work)
                for v, p in relations:
                    e.add_relation(v, p)
                for r in rows:
                    e.learn(r)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)
                if e.conflict:
                    continue
                e.set_domain(0, hi=1)
                e.limit = 5000
                e.saturate()
                assert_sound(self, e.d, e.conflict, [w for w in good if w[0] <= 1])
                self.assertLessEqual(e.work, e.limit)

    def test_capacitated_relations_sound_against_enumeration(self):
        from _presolve_test_target.kernels import Cardinality

        rng = random.Random(730)
        for _ in range(160):
            n = rng.randrange(2, 5)
            ds = [Domain.finite(rng.sample(range(4), rng.randrange(1, 5))) for _ in range(n)]
            counted = rng.choice((True, False))
            values = tuple(sorted(rng.sample(range(4), rng.randrange(1, 4))))
            closed = rng.choice((True, False))
            if counted:
                ds += [
                    Domain.finite(rng.sample(range(n + 1), rng.randrange(1, n + 2))) for _ in values
                ]
            spec = Cardinality(values, counted, closed)
            good = []
            for w in worlds(ds):
                items = w[:n]
                if counted:
                    valid = (not closed or all(v in values for v in items)) and tuple(
                        items.count(v) for v in values
                    ) == w[n:]
                else:
                    valid = all(items.count(v) <= 1 for v in items if v not in values)
                if valid:
                    good.append(w)
            for work in (0, 100, 1000, 30000):
                e = Engine(ds, graph=False, work=work)
                e.add_relation(range(len(ds)), spec)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_language_support_is_exact_for_independent_columns(self):
        from _presolve_test_target.kernels import Language, language_support, language_bounds

        rng = random.Random(731)
        for _ in range(120):
            n = rng.randrange(1, 6)
            ds = [Domain.finite(rng.sample(range(3), rng.randrange(1, 4))) for _ in range(n)]
            layers = tuple(
                tuple((a, v, b) for a, v, b in product(range(3), repeat=3) if rng.randrange(3) == 0)
                for _ in ds
            )
            accepting = frozenset(rng.sample(range(3), rng.randrange(1, 4)))
            spec = Language(layers, 0, accepting)
            good = []
            for w in worlds(ds):
                states = {0}
                for layer, v in zip(layers, w):
                    states = {b for a, x, b in layer if a in states and x == v}
                if states & accepting:
                    good.append(w)
            expected = tuple(set(col) for col in zip(*good)) if good else None
            self.assertEqual(language_support(spec, ds, lambda n: None), expected)
            weights = [rng.randrange(-5, 6) for _ in ds]
            scores = [sum(a * v for a, v in zip(weights, w)) for w in good]
            self.assertEqual(
                language_bounds(spec, weights, lambda n: None, ds),
                (min(scores), max(scores)) if scores else None,
            )

            for work in (0, 20, 100, 10000):
                e = Engine(ds, graph=False, work=work)
                e.add_relation(range(n), spec)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_weighted_language_activity_sound_with_aliased_columns(self):
        from _presolve_test_target.kernels import Language

        rng = random.Random(736)
        for _ in range(120):
            ds = [Domain(0, 2)] * 4 + [Domain(-20, 20)]
            members = tuple(rng.choices(range(4), k=5))
            layers = tuple(
                tuple(
                    (a, v, b)
                    for a, v, b in product(range(2), range(3), range(2))
                    if rng.randrange(3)
                )
                for _ in members
            )
            spec = Language(layers, 0, frozenset({1}))
            weights = [rng.randrange(-3, 4) for _ in range(4)]
            row = eq(list(enumerate(weights)) + [(4, -1)], 0)
            good = []
            for w in product(range(3), repeat=4):
                states = {0}
                for i, layer in zip(members, layers):
                    states = {b for a, v, b in layer if a in states and v == w[i]}
                z = sum(a * v for a, v in zip(weights, w))
                if states & spec.accepting and ds[-1].contains(z):
                    good.append(w + (z,))
            for work in (0, 50, 250, 10000):
                e = Engine(ds, graph=False, work=work)
                e.add_relation(members, spec)
                e.learn(row)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_weighted_assignment_bounds_match_exhaustive_search(self):
        from _presolve_test_target.kernels import assignment_bounds

        rng = random.Random(308)
        for _ in range(250):
            n = rng.randrange(2, 6)
            universe = tuple(range(-3, rng.randrange(0, 4)))
            ds = [
                tuple(sorted(rng.sample(universe, rng.randrange(1, len(universe) + 1))))
                for _ in range(n)
            ]
            weights = [rng.randrange(-7, 8) for _ in range(n)]
            scores = [
                sum(a * v for a, v in zip(weights, w)) for w in product(*ds) if len(set(w)) == n
            ]
            expected = (min(scores), max(scores)) if scores else None
            self.assertEqual(assignment_bounds(ds, weights, lambda n: None), expected)

    def test_weighted_allocation_bounds_match_exhaustive_search(self):
        from _presolve_test_target.kernels import assignment_bounds

        rng = random.Random(1971)
        for _ in range(350):
            n = rng.randrange(1, 6)
            values = tuple(range(-1, rng.randrange(1, 4)))
            ds = [
                tuple(sorted(rng.sample(values, rng.randrange(1, len(values) + 1))))
                for _ in range(n)
            ]
            weights = [rng.randrange(-5, 6) for _ in range(n)]
            limits = {v: tuple(sorted(rng.choices(range(n + 1), k=2))) for v in values}
            costs = {v: rng.randrange(-7, 8) for v in values}
            scores = [
                sum(a * v + costs[v] for a, v in zip(weights, w))
                for w in product(*ds)
                if all(lo <= w.count(v) <= hi for v, (lo, hi) in limits.items())
            ]
            expected = (min(scores), max(scores)) if scores else None
            self.assertEqual(
                assignment_bounds(ds, weights, lambda n: None, limits=limits, column_cost=costs),
                expected,
            )

    def test_weighted_cardinality_activity(self):
        from _presolve_test_target.kernels import Cardinality

        ds = [Domain(1, 3)] * 4 + [Domain(1, 1), Domain(2, 2), Domain(1, 1), Domain(0, 50)]
        e = Engine(ds, graph=False)
        e.add_relation(range(7), Cardinality((1, 2, 3)))
        e.learn(eq({0: 1, 1: 2, 2: 3, 3: 4, 7: -1}, 0))
        e.saturate()
        self.assertFalse(e.conflict)
        self.assertEqual((e.d[7].lo, e.d[7].hi), (17, 23))

    def test_weighted_cardinality_with_aliases_and_variable_counts(self):
        from _presolve_test_target.kernels import Cardinality

        rng = random.Random(1973)
        for _ in range(100):
            ds = [Domain(0, 2)] * 3 + [Domain(0, 4)] * 3 + [Domain(-15, 15)]
            members = tuple(rng.choices(range(3), k=4)) + tuple(rng.choices(range(3, 6), k=3))
            weights = [rng.randrange(-3, 4) for _ in range(6)]
            row = eq(list(enumerate(weights)) + [(6, -1)], 0)
            good = []
            for w in product(*(d.small(32) for d in ds[:-1])):
                items = tuple(w[i] for i in members[:4])
                if tuple(items.count(v) for v in range(3)) == tuple(w[i] for i in members[4:]):
                    z = sum(a * v for a, v in zip(weights, w))
                    if ds[6].contains(z):
                        good.append(w + (z,))
            for work in (0, 100, 1000, 30000):
                e = Engine(ds, graph=False, work=work)
                e.add_relation(members, Cardinality((0, 1, 2)))
                e.learn(row)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_uniform_nonpermutation_weighted_activity(self):
        e = Engine([Domain(0, 4)] * 3 + [Domain(-100, 100)], graph=False)
        e.add_distinct(range(3))
        e.learn(eq({0: 1, 1: -2, 2: 3, 3: -1}, 0))
        e.saturate()
        self.assertFalse(e.conflict)
        scores = [
            a - 2 * b + 3 * c for a, b, c in product(range(5), repeat=3) if len({a, b, c}) == 3
        ]
        self.assertEqual((e.d[3].lo, e.d[3].hi), (min(scores), max(scores)))

    def test_matching_prunes_hall_subset_and_infeasibility(self):
        ds = [Domain(0, 1), Domain(0, 1), Domain(0, 4)]
        e = Engine(ds, graph=False)
        e.add_distinct(range(3))
        self.assertFalse(e.saturate().conflict)
        self.assertEqual(e.d[2], Domain(2, 4))
        e = Engine([Domain(0, 1)] * 3 + [Domain(0, 5)], graph=False)
        e.add_distinct(range(4))
        self.assertTrue(e.saturate().conflict)

    def test_weighted_matching_propagates_through_affine_row(self):
        ds = [Domain(0, 1), Domain(0, 2), Domain(1, 4), Domain(-100, 100)]
        weights = (2, 3, 5)
        row = eq({0: 2, 1: 3, 2: 5, 3: -1}, 0)
        scores = [
            sum(a * v for a, v in zip(weights, w)) for w in worlds(ds[:3]) if len(set(w)) == 3
        ]
        e = Engine(ds, graph=False)
        e.add_distinct(range(3))
        e.learn(row)
        self.assertFalse(e.saturate().conflict)
        self.assertEqual((e.d[3].lo, e.d[3].hi), (min(scores), max(scores)))

    def test_matching_sound_under_budget_exhaustion(self):
        rng = random.Random(987)
        for _ in range(100):
            n = rng.randrange(3, 6)
            ds = [
                Domain.finite(rng.sample(range(-3, 4), rng.randrange(1, 8))) for _ in range(n)
            ] + [Domain(-10, 10)]
            row = eq({i: rng.randrange(-4, 5) or 1 for i in range(n + 1)}, rng.randrange(-10, 11))
            good = [w for w in worlds(ds) if len(set(w[:n])) == n and row.holds(w)]
            for work in (0, 30, 200, 2000, 10000):
                e = Engine(ds, graph=False, work=work)
                e.add_distinct(range(n))
                e.learn(row)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_permutation_support_matches_bruteforce(self):
        from itertools import permutations
        from _presolve_test_target.kernels import permutation_support

        rng = random.Random(385)
        for _ in range(160):
            n = rng.randint(3, 7)
            values = tuple(sorted(rng.sample(range(-10, 11), n)))
            ds = [Domain.finite(rng.sample(values, rng.randint(1, n))) for _ in values]
            terms = tuple((i, rng.randint(-40, 40)) for i in range(n))
            witness = rng.sample(values, n)
            rhs = sum(a * witness[i] for i, a in terms) + rng.choice((0, 0, 1))
            worlds = [
                w
                for w in permutations(values)
                if all(d.contains(v) for d, v in zip(ds, w))
                and sum(a * w[i] for i, a in terms) == rhs
            ]
            result = dict(permutation_support(terms, ds, values, rhs, lambda n: None))
            self.assertEqual(result, {i: {w[i] for w in worlds} for i in range(n)})
            for work in (0, 5, 50, 1000, 150000):
                e = Engine(ds, work=work, graph=False)
                e.add_distinct(range(n))
                e.learn(eq(terms, rhs))
                e.saturate()
                assert_sound(self, e.d, e.conflict, worlds)
                self.assertLessEqual(e.work, work)

    def test_rank_congruence_maps_back_to_original_coordinates(self):
        ds = [Domain(0, 60, step=2), Domain(0, 60, step=3)]
        row = eq({0: 1, 1: 1}, 35)
        expected = [w for w in product(*(d.small(100) for d in ds)) if row.holds(w)]
        for work in (0, 20, 100, 10000):
            e = Engine(ds, progressions=True, work=work)
            e.learn(row)
            e.saturate()
            assert_sound(self, e.d, e.conflict, expected)
        self.assertEqual(e.d[0].small(100), tuple(w[0] for w in expected))
        self.assertEqual(e.d[0].step, 6)

    def test_permutation_activity_bounds_external_variable(self):
        ds = [Domain(0, 3)] * 4 + [Domain(-100, 100)]
        e = Engine(ds, graph=False)
        e.add_distinct(range(4))
        e.learn(eq({0: 2, 1: 3, 2: 5, 3: 7, 4: -1}, 0))
        e.saturate()
        self.assertFalse(e.conflict)
        self.assertEqual((e.d[4].lo, e.d[4].hi), (17, 34))

    def test_permutation_activity_detects_impossible_weighted_row(self):
        e = Engine([Domain(0, 3)] * 4, graph=False)
        e.add_distinct(range(4))
        e.learn(eq({0: 2, 1: 3, 2: 5, 3: 7}, 35))
        self.assertTrue(e.saturate().conflict)

    def test_mixed_permutation_rows_sound(self):
        from itertools import permutations

        rng = random.Random(938)
        for _ in range(120):
            n = rng.randrange(3, 6)
            values = tuple(sorted(rng.sample(range(-8, 9), n)))
            ds = [Domain.finite(values)] * n + [Domain(-10, 10)]
            terms = [(i, rng.randint(-4, 4)) for i in range(n)] + [(n, rng.choice((-3, -1, 1, 2)))]
            lo = rng.randrange(-20, 20)
            row = Row.make(terms, lo, lo + rng.randrange(8))
            worlds = [
                (*w, z) for w in permutations(values) for z in range(-10, 11) if row.holds((*w, z))
            ]
            for work in (0, 50, 500, 10000):
                e = Engine(ds, graph=False, work=work)
                e.add_distinct(range(n))
                e.learn(row)
                e.saturate()
                assert_sound(self, e.d, e.conflict, worlds)
                self.assertLessEqual(e.work, work)

    def test_disjoint_tables_combine_activity(self):
        ds = [Domain(0, 3)] * 4 + [Domain(0, 12)]
        e = Engine(ds, graph=False)
        e.add_table(0, 1, tuple((i, 3 - i) for i in range(4)))
        e.add_table(2, 3, tuple((i, 3 - i) for i in range(4)))
        e.learn(eq({0: 1, 1: 1, 2: 1, 3: 1, 4: -1}, 0))
        self.assertFalse(e.saturate().conflict)
        self.assertEqual(e.d[4].lo, 6)
        self.assertEqual(e.d[4].hi, 6)

    def test_joined_functions_filter_exact_support(self):
        ds = [Domain(0, 6)] * 3
        f = (0, 2, 1, 4, 3, 6, 5)
        g = (5, 4, 3, 2, 1, 0, 6)
        e = Engine(ds, graph=False)
        e.add_table(0, 1, enumerate(f))
        e.add_table(0, 2, enumerate(g))
        e.learn(eq({1: 1, 2: 1}, 6))
        self.assertFalse(e.saturate().conflict)
        self.assertEqual(e.d[0].small(10), (1, 3, 5))
        self.assertEqual(e.d[1].small(10), (2, 4, 6))
        self.assertEqual(e.d[2].small(10), (0, 2, 4))

    def test_natural_join_correlates_reordered_functional_columns(self):
        e = Engine([Domain(0, 3)] * 3, graph=False)
        e.add_relation((1, 0), tuple((i, i) for i in range(4)))
        e.add_relation((2, 0), tuple((3 - i, i) for i in range(4)))
        e.learn(eq({1: 1, 2: 1}, 3))
        e.saturate()
        self.assertFalse(e.conflict)
        self.assertEqual(len(e.tables), 1)
        self.assertEqual(e.stats["table_joins"], 1)

    def test_two_column_join_detects_hidden_inconsistency(self):
        # Both relations individually support every column value.
        # Their common two-column projections are disjoint.
        e = Engine([Domain(0, 1)] * 4, graph=False)
        e.add_relation((0, 1, 2), tuple((a, a, b) for a, b in product(range(2), repeat=2)))
        e.add_relation((3, 1, 0), tuple((b, a, 1 - a) for a, b in product(range(2), repeat=2)))
        self.assertTrue(e.saturate().conflict)

    def test_bounded_natural_join_preserves_full_conjunction(self):
        from _presolve_test_target.kernels import join_tables, Budget

        rng = random.Random(1998)
        universe = tuple(product(range(3), repeat=3))
        for _ in range(200):
            xs, ys = (tuple(rng.sample(range(4), 3)) for _ in range(2))
            a, b = (tuple(rng.sample(universe, rng.randrange(1, 20))) for _ in range(2))
            good = [
                w
                for w in product(range(3), repeat=4)
                if tuple(w[i] for i in xs) in a and tuple(w[i] for i in ys) in b
            ]
            for cap, work in ((0, 0), (2, 1000), (256, 1000)):
                meter = Budget(work)
                result = join_tables((xs, a), (ys, b), cap, meter)
                self.assertLessEqual(meter.work, work)
                if result is None:
                    continue
                members, rows = result
                self.assertLessEqual(len(rows), cap)
                self.assertEqual(len(set(members)), len(members))
                self.assertEqual(
                    good,
                    [
                        w
                        for w in product(range(3), repeat=4)
                        if tuple(w[i] for i in members) in rows
                    ],
                )

    def test_nary_relation_and_shared_key_soundness(self):
        rng = random.Random(901)
        universe = tuple(product(range(-2, 3), repeat=3))
        for _ in range(100):
            ds = [Domain.finite(rng.sample(range(-2, 3), rng.randint(1, 5))) for _ in range(4)]
            table = tuple(rng.sample(universe, rng.randrange(1, 30)))
            function = tuple((x, rng.randrange(-2, 3)) for x in range(-2, 3))
            if rng.randrange(2):
                table = tuple((x, rng.randrange(-2, 3), rng.randrange(-2, 3)) for x in range(-2, 3))
            rows = []
            for j in range(2):
                lo = rng.randrange(-6, 7)
                rows.append(
                    Row.make({i: rng.randrange(-3, 4) for i in range(4)}, lo, lo + rng.randrange(5))
                )
            good = [
                w
                for w in worlds(ds)
                if w[:3] in table and (w[0], w[3]) in function and all(r.holds(w) for r in rows)
            ]
            for work in (0, 20, 100, 1000, 10000):
                e = Engine(ds, graph=False, work=work)
                e.add_relation((0, 1, 2), table)
                e.add_table(0, 3, function)
                for r in rows:
                    e.learn(r)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_relation_with_repeated_member(self):
        for pairs, expected in ((((0, 1), (2, 2)), (2,)), (((0, 1),), ())):
            e = Engine([Domain(0, 2)])
            e.add_table(0, 0, pairs)
            e.saturate()
            self.assertEqual(e.conflict, not expected)
            if expected:
                self.assertEqual(e.d[0].small(10), expected)

    def test_progressions_and_finite_relations_share_exact_domains(self):
        n = 10**12
        ds = [Domain(0, 10 * n), Domain(0, n), Domain(0, n), Domain(0, 10 * n + 3), Domain(0, 3)]
        rows = [eq({0: 1, 1: -10, 2: -10}, 0), eq({3: 1, 0: -1}, 3)]
        table = ((3, 0), (13, 1), (10 * n + 2, 2), (10 * n + 3, 3))
        exact = Engine(ds, progressions=True, work=10000)
        for r in rows:
            exact.learn(r)
        exact.add_table(3, 4, table)
        exact.saturate()
        self.assertFalse(exact.conflict)
        self.assertEqual(exact.d[3].small(10), (3, 13, 10 * n + 3))
        self.assertEqual(exact.d[4].small(10), (0, 1, 3))
        self.assertEqual(exact.d[0].step, 10)

        # A large numerical span never needs expansion, even without tables.
        exact = Engine(ds, progressions=True, work=10000)
        for r in rows:
            exact.learn(r)
        exact.saturate()
        self.assertEqual(exact.d[0].step, 10)
        self.assertEqual(exact.d[3].step, 10)
        self.assertEqual(exact.d[3].residue, 3)
        self.assertIsNone(exact.d[3].small(256))

    def test_rank_arithmetic_with_signed_sparse_domains(self):
        rng = random.Random(273)
        for _ in range(160):
            ds = [
                Domain(-6, 6).intersect(step=rng.randint(1, 4), residue=rng.randrange(4))
                for i in range(3)
            ]
            if rng.randrange(2):
                ds[1] = Domain.finite(rng.sample(ds[1].small(20), 2)) if ds[1].size >= 2 else ds[1]
            rows = []
            for j in range(3):
                a = {i: rng.randint(-4, 4) for i in range(3)}
                lo = rng.randint(-12, 12)
                rows.append(Row.make(a, lo, lo + rng.randrange(4)))
            good = [w for w in product(*(d.small(20) for d in ds)) if all(r.holds(w) for r in rows)]
            for work in (0, 13, 200, 4000):
                e = Engine(ds, progressions=True, work=work)
                for r in rows:
                    e.learn(r)
                e.saturate()
                assert_sound(self, e.d, e.conflict, good)
                self.assertLessEqual(e.work, work)

    def test_cover_definitions_use_general_witness_queries(self):
        # The lower bounds are independent; their sum determines the minimum
        # of a defined result, although ordinary box propagation cannot.
        ds = [Domain(0, 5)] * 6 + [Domain(0, 30)]
        rows = [Row.make({i: 1, i + 1: 1}, lo=3) for i in (0, 2, 4)]
        rows += [eq({**{i: 1 for i in range(6)}, 6: -1}, 0)]
        e = Engine(ds, cover=True, work=10000)
        for r in rows:
            e.learn(r)
        e.saturate()
        self.assertFalse(e.conflict)
        self.assertEqual(e.d[6].lo, 9)

    def test_difference_graph_snapshot_exact_interval_closure(self):
        from _presolve_test_target.kernels import DifferenceGraph, Budget

        rng = random.Random(822)
        for acyclic in (False, True):
            for _ in range(150):
                ds = [Domain(-2, 2)] * 4
                edges = []
                for _ in range(rng.randrange(1, 10)):
                    u, v = rng.sample(range(4), 2)
                    if acyclic:
                        u, v = sorted((u, v))
                    edges.append((u, v, rng.randrange(-4, 5)))
                good = [w for w in worlds(ds) if all(w[v] - w[u] <= c for u, v, c in edges)]
                for work in (0, 10, 50, 10000):
                    meter = Budget(work)
                    graph = DifferenceGraph(ds, edges, meter)
                    try:
                        narrowed, bad = graph.bounds()
                    except Exhausted:
                        self.assertLessEqual(meter.work, work)
                        continue
                    self.assertLessEqual(meter.work, work)
                    self.assertEqual(bad, not good)
                    if good:
                        self.assertEqual(
                            tuple(narrowed), tuple(Domain(min(col), max(col)) for col in zip(*good))
                        )
                # A scoped graph must not change its base domains or edges.
                self.assertEqual(ds, [Domain(-2, 2)] * 4)

    def test_difference_graph_queries_refresh_on_row_and_domain_updates(self):
        e = Engine([Domain(0, 20)] * 3, algebra=False)
        e.learn(Row.make({0: 1, 1: -1}, hi=-2))
        e.learn(Row.make({1: 1, 2: -1}, hi=-3))
        self.assertEqual(e.ask(Row.make({0: 1, 2: -1}, hi=-5)), "TRUE")
        self.assertEqual(e.ask(Row.make({0: 1, 2: -1}, hi=-6)), "UNKNOWN")
        e.learn(Row.make({0: 1, 1: -1}, hi=-4))
        self.assertEqual(e.ask(Row.make({0: 1, 2: -1}, hi=-7)), "TRUE")
        e.set_domain(0, hi=0)
        e.set_domain(2, lo=10)
        self.assertEqual(e.ask(Row.make({0: 1, 2: -1}, hi=-10)), "TRUE")

    def test_graph_table_distinct_and_congruence(self):
        e = Engine([Domain(0, 10)] * 3)
        e.learn(Row.make({0: 1, 1: -1}, hi=-2))
        e.learn(Row.make({1: 1, 2: -1}, hi=-3))
        e.saturate()
        self.assertEqual(e.ask(Row.make({0: 1, 2: -1}, hi=-5)), "TRUE")
        e.learn(Row.make({0: 1, 2: -1}, lo=-4))
        self.assertTrue(e.saturate().conflict)
        e = Engine([Domain(0, 2), Domain(0, 2), Domain(1, 1)])
        e.add_distinct((0, 2))
        e.add_table(0, 1, [(0, 2), (1, 1), (2, 0)])
        e.learn(eq({0: 1}, 0))
        self.assertEqual(e.saturate().d[1].lo, 2)
        e = Engine([Domain(-3, 3)] * 2)
        e.learn(eq({0: 2, 1: 3}, 1))
        e.saturate()
        self.assertEqual(e.d[1].small(16), (-1, 1))

    def test_reduction_cache_respects_budget_and_domains(self):
        e = Engine([Domain(-10, 10)] * 3, graph=False)
        e.basis = {0: eq({0: 2, 1: -3}, 1), 1: eq({1: 3, 2: -2}, 2)}
        a = ((0, 1), (2, -1))
        expected = e._bound(a), e.work
        e.work = 0
        self.assertEqual((e._bound(a), e.work), expected)
        e.work, e.limit = 0, expected[1] - 1
        with self.assertRaises(Exhausted):
            e._bound(a)
        e.work, e.limit = 0, 400_000
        e.set_domain(2, 0, 0)
        fresh = Engine(e.d, graph=False)
        fresh.basis = e.basis.copy()
        self.assertEqual(e._bound(a), fresh._bound(a))
        self.assertEqual(e.work, fresh.work)

    def test_sparse_reduction_matches_fraction_reference(self):
        rng = random.Random(72)
        for _ in range(120):
            e = Engine([Domain(-9, 9)] * 8, graph=False)
            e.basis = {
                i: eq({i: rng.randrange(1, 6), i + 1: -1}, rng.randrange(-8, 9)) for i in range(7)
            }
            a = tuple((i, rng.choice((-3, -1, 1, 2))) for i in sorted(rng.sample(range(8), 3)))
            p, c, work = dict((i, Fraction(v)) for i, v in a), Fraction(0), 0
            for i, r in sorted(e.basis.items()):
                if i not in p:
                    continue
                work += len(r.a) + len(p)
                q = p[i] / r.a[0][1]
                c += q * r.lo
                for j, v in r.a:
                    p[j] = p.get(j, 0) - q * v
                    if not p[j]:
                        del p[j]
            lo, hi = e.activity(a)
            l, h = e.activity(p.items())
            l, h = l + c, h + c
            self.assertEqual(
                e._bound(a),
                (
                    max(lo, ceildiv(l.numerator, l.denominator)),
                    min(hi, h.numerator // h.denominator),
                ),
            )
            self.assertEqual(e.work, work)

    def test_exhaustive_small_models_and_queries(self):
        rng = random.Random(811)
        for k in range(100):
            ds = [Domain.finite(rng.sample(range(-2, 3), rng.randrange(1, 6))) for _ in range(4)]
            rows = []
            for _ in range(rng.randrange(1, 6)):
                a = {i: rng.randrange(-3, 4) for i in range(4)}
                b = rng.randrange(-5, 6)
                rows.append(Row.make(a, b, b + rng.randrange(3)))
            solutions = [x for x in worlds(ds) if all(r.holds(x) for r in rows)]
            for limit in (k % 23, 4_000):
                e = Engine(ds, work=limit)
                for r in rows:
                    e.learn(r)
                e.saturate()
                assert_sound(self, e.d, e.conflict, solutions)
                self.assertLessEqual(e.work, limit)
                target = Row.make({0: 2, 3: -1}, hi=k % 5 - 2)
                answer = e.ask(target)
                if solutions:
                    self.assertNotEqual(answer, "INCONSISTENT")
                    if answer in ("TRUE", "FALSE"):
                        self.assertTrue(
                            all(target.holds(x) == (answer == "TRUE") for x in solutions)
                        )
                exact = Engine(ds, work=limit, progressions=True, primes=(2, 3))
                for row in rows:
                    exact.learn(row)
                exact.saturate()
                assert_sound(self, exact.d, exact.conflict, solutions)
                self.assertLessEqual(exact.work, limit)

    def test_signed_partitions_and_exhaustion(self):
        ds = [Domain(-2, 2)] * 2 + [Domain(0, 1)] * 2
        guards = ((2, 0), (3, 1))
        cases = ((eq({0: 1, 1: -1}, 0),), (eq({0: 1, 1: 1}, 0),))
        block = Block((0, 1), guards, cases)
        rows = [eq({0: 1, 1: 1}, 0), eq({0: 1}, 1)]
        good = [
            x
            for x in worlds(ds)
            if sum(x[i] == v for i, v in guards) == 1
            and all(r.holds(x) for r in rows)
            and all(r.holds(x) for (i, v), case in zip(guards, cases) if x[i] == v for r in case)
        ]
        for limit in (0, 8, 3000):
            r = partition_run(ds, rows, [block], limit)
            assert_sound(self, r.domains, r.conflict, good)
            self.assertLessEqual(r.stats["work"], limit)
            if limit == 3000:
                self.assertEqual((r.domains[2].lo, r.domains[3].lo), (1, 1))
            r = infer(
                ds,
                rows,
                eos=[guards],
                guarded=[GuardedRow((g,), case[0]) for g, case in zip(guards, cases)],
                policy=AnalysisPolicy(work=limit),
            )
            assert_sound(self, r.domains, r.conflict, good)
            self.assertLessEqual(r.stats["work"], limit)

    def test_projection_ignores_already_external_equations(self):
        pair = [eq({0: 1, 1: 1}, 5), eq({1: 1, 2: 1}, 4)]
        self.assertEqual(project_equalities(pair, [])[0], [])
        self.assertEqual(project_equalities(pair, [3])[0], [])
        rows = [eq({i: 1}, 0) for i in range(3, 23)] + pair
        projected, _ = project_equalities(rows, [1], output_cap=1)
        self.assertEqual(len(projected), 1)
        row, certificate = projected[0]
        self.assertEqual(row, eq({0: 1, 2: -1}, 1))
        self.assertEqual(set(certificate), {20, 21})

    def test_projection_certificates_randomized(self):
        rng = random.Random(44)
        for _ in range(500):
            witness = [rng.randrange(3) for i in range(4)]
            rows = []
            for j in range(5):
                a = {i: rng.randrange(-2, 3) for i in range(4)}
                rows.append(eq(a, sum(a[i] * witness[i] for i in range(4))))
            internal = {rng.randrange(4)}
            projected, _ = project_equalities(rows, internal)
            for row, certificate in projected:
                self.assertFalse(any(i in internal for i, _ in row.a))
                self.assertTrue(all(any(i in internal for i, _ in rows[j].a) for j in certificate))
            for values in product(range(3), repeat=4):
                if all(r.holds(values) for r in rows):
                    self.assertTrue(all(r.holds(values) for r, _ in projected))

    def test_projection_and_cover(self):
        rows = [eq({0: 1, 1: 1}, 5), eq({1: 1, 2: 1}, 4)]
        projected, _ = project_equalities(rows, [1])
        self.assertIn(eq({0: 1, 2: -1}, 1), [r for r, _ in projected])
        ds = [Domain(0, 8)] * 3
        query = WitnessBounds(ds)
        query.add(Row.make({0: 1, 1: 1}, hi=8))
        self.assertEqual(query.bounds({0: 1, 1: 1}), (0, 8))
        self.assertIsNone(Domain(0, 10, step=2).intersect(step=2, residue=1))


if __name__ == "__main__":
    unittest.main()

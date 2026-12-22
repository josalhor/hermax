"""Common equality and modular primitives; solver-free equivalence tests."""

from itertools import product
from random import Random
import unittest

from test_arithmetic import Domain, Row, eq
from _presolve_test_target.kernels import (
    align_interval,
    linear_congruence,
    reduce_equality,
    order_mask,
    eliminate,
)
from _presolve_test_target.engine import Engine
from _presolve_test_target.planner import Entry
from _presolve_test_target.queries import project_equalities, substitute_rows
from _presolve_test_target.queries import prune_affine as prune


class SharedEqualityTests(unittest.TestCase):
    def test_shared_order_window_is_exact(self):
        from _presolve_test_target.kernels import order_window, ladder_implications
        from _presolve_test_target.planner import ladder_cost

        for a, b, c, d, shift in product(range(-2, 3), repeat=5):
            if a > b or c > d:
                continue
            window = order_window(a, b, c, d, shift)
            rows = tuple(ladder_implications(window, lambda k: k - a, lambda k: 10 + k - c, shift))
            cost = ladder_cost(Row.make({0: 1, 1: -1}, hi=shift), [Domain(a, b), Domain(c, d)])
            self.assertEqual(cost.clauses, len(rows))
            self.assertEqual(cost.literals, sum(map(len, rows)))
            for x, y in product(range(a, b + 1), range(c, d + 1)):
                true = set(range(1, x - a + 1)) | set(range(11, 11 + y - c))
                holds = all(
                    any((lit in true) if lit > 0 else (-lit not in true) for lit in row)
                    for row in rows
                )
                self.assertEqual(holds, x <= y + shift)
        huge = 10**30
        cost = ladder_cost(Row.make({0: 1, 1: -1}, hi=0), [Domain(0, huge)] * 2)
        self.assertEqual(cost.clauses, huge)

    def test_shared_components_match_mutual_reachability(self):
        from _presolve_test_target.kernels import components

        rng = Random(523)
        for _ in range(120):
            n = rng.randrange(1, 12)
            graph = [[v for v in range(n) if rng.randrange(4) == 0] for u in range(n)]
            reverse = [[u for u in range(n) if v in graph[u]] for v in range(n)]
            for excluded in (-1, rng.randrange(n)):
                groups = components(graph, reverse, excluded)
                vertices = set(range(n)) - {excluded}
                membership = {u: i for i, g in enumerate(groups) for u in g}
                self.assertEqual(set(membership), vertices)
                reach = {}
                for u in vertices:
                    seen = {u}
                    todo = [u]
                    for x in todo:
                        for v in graph[x]:
                            if v in vertices and v not in seen:
                                seen.add(v)
                                todo.append(v)
                    reach[u] = seen
                for u, v in product(vertices, repeat=2):
                    self.assertEqual(
                        membership[u] == membership[v], u in reach[v] and v in reach[u]
                    )
                    if v in reach[u]:
                        self.assertLessEqual(membership[u], membership[v])

    def test_congruence_and_alignment(self):
        for a, rhs, m in product(range(-7, 8), range(-9, 10), range(1, 10)):
            solution = linear_congruence(a, rhs, m)
            expected = tuple(x for x in range(-20, 21) if (a * x - rhs) % m == 0)
            if solution is None:
                self.assertFalse(expected)
                continue
            period, residue = solution
            lo, hi = align_interval(-20, 20, period, residue)
            self.assertEqual(tuple(range(lo, hi + 1, period)), expected)

    def test_nondivisible_residual_is_not_a_zero_certificate(self):
        basis = {0: eq({0: 1, 1: 1}, 0)}
        r = eq({0: 1, 1: -1}, 1)
        result = reduce_equality(Row, r, basis, 32, 128, lambda n: None)
        self.assertIsNotNone(result)
        self.assertFalse(result.eq)
        entries = [Entry(basis[0]), Entry(r)]
        self.assertEqual(prune(entries, [True] * 2, ())[0], (True, True))
        engine = Engine([Domain(-2, 2)] * 2)
        for e in entries:
            engine.learn(e.row)
        self.assertTrue(engine.saturate().conflict)

    def test_affine_witness_reduces_arbitrary_queries_without_admitting_target(self):
        from _presolve_test_target.queries import AffineWitness
        from _presolve_test_target.kernels import Budget

        q = AffineWitness(Budget(20000))
        # The target has a leading free column; the pivot is not first.
        q.add(eq({1: 2, 2: -3}, 1))
        q.add(Row.make({0: 1, 2: 3}, hi=7))
        target = Row.make({0: 1, 1: 2}, hi=8)
        self.assertTrue(q.implies(target))
        self.assertFalse(q.implies(Row.make({0: 1, 1: 2}, hi=7)))
        self.assertNotIn(target.a, q.ranges)

    def test_random_affine_witness_implications_are_sound(self):
        from _presolve_test_target.queries import AffineWitness
        from _presolve_test_target.kernels import Budget, Exhausted

        rng = Random(999)
        worlds = tuple(product(range(-2, 3), repeat=4))
        proved = 0
        for _ in range(150):
            w = rng.choice(worlds)
            rows = []
            for j in range(3):
                co = {i: rng.choice((-3, -2, -1, 1, 2, 3)) for i in rng.sample(range(4), 2)}
                rhs = sum(a * w[i] for i, a in co.items())
                rows.append(Row.make(co, rhs, rhs if j != 2 else None))
            targets = [
                Row.make(
                    {i: rng.randrange(-3, 4) for i in range(4)},
                    *rng.choice(((None, 2), (-2, None), (0, 0))),
                )
                for _ in range(5)
            ]
            # Include a certified consequence, not only random negatives.
            targets.append(Row.make(rows[0].a, hi=rows[0].hi))
            good = [w for w in worlds if all(r.holds(w) for r in rows)]
            self.assertTrue(good)
            for work in (0, 10, 40, 20000):
                meter = Budget(work)
                q = AffineWitness(meter)
                try:
                    for r in rows:
                        q.add(r)
                    for target in targets:
                        if q.implies(target):
                            proved += 1
                            self.assertTrue(all(target.holds(w) for w in good))
                except Exhausted:
                    pass
                self.assertLessEqual(meter.work, work)
        self.assertGreaterEqual(proved, 150)

    def test_row_span_and_protected_entries(self):
        a = Entry(eq({0: 1, 1: 1}, 3))
        b = Entry(eq({1: 1, 2: 1}, 4))
        implied = Entry(eq({0: 1, 2: -1}, -1))
        protected = Entry(implied.row, label="native_global_affine")
        self.assertEqual(prune([a, b, implied], (True,) * 3, ())[0], (True, True, False))
        self.assertTrue(prune([a, b, protected], (True,) * 3, ())[0][-1])
        scoped = Entry(b.row, hard=False, guard=(3, 1))
        self.assertTrue(prune([a, scoped, implied], (True,) * 3, ())[0][-1])
        self.assertTrue(prune([a, b, implied], (True, False, True), ())[0][-1])
        for budget in range(35):
            mask, stats = prune([a, b, implied], (True,) * 3, (), budget=budget)
            self.assertLessEqual(stats["affine_work"], budget)
            self.assertTrue(mask[0] and mask[1])

    def test_order_overlay_matches_native_insertion_order(self):
        rng = Random(197)
        for _ in range(120):
            original = {}
            for _ in range(100):
                u, v, w = rng.randrange(12), rng.randrange(12), rng.randrange(-8, 9)
                neighbors = original.setdefault(u, {})
                neighbors[v] = max(neighbors.get(v, w), w)
            trial = [
                (rng.randrange(12), rng.randrange(12), rng.randrange(-15, 16))
                if rng.randrange(5)
                else None
                for _ in range(80)
            ]
            current = {i: dict(row) for i, row in original.items()}
            expected = []
            for item in trial:
                if item is None:
                    expected.append(True)
                    continue
                u, v, w = item
                row = current.setdefault(u, {})
                implied = (v in row and row[v] >= w) or any(
                    v in current.get(mid, {}) and a + current[mid][v] >= w
                    for mid, a in list(row.items())[:8]
                )
                expected.append(not implied)
                if not implied:
                    row[v] = max(row.get(v, w), w)
            snapshot = {i: dict(row) for i, row in original.items()}
            self.assertEqual(order_mask(original, trial), tuple(expected))
            self.assertEqual(original, snapshot)

    def test_elimination_preserves_signed_inequalities(self):
        rng = Random(829)
        worlds = tuple(product(range(-3, 4), repeat=3))
        for _ in range(180):
            a = {i: rng.choice((-5, -2, -1, 1, 2, 5)) for i in range(3)}
            b = {i: rng.choice((-4, -3, -1, 1, 3, 4)) for i in range(3)}
            witness = rng.choice(worlds)
            q = eq(b, sum(b[i] * witness[i] for i in b))
            rhs = rng.randrange(-8, 9)
            r = Row.make(a, *rng.choice(((rhs, None), (None, rhs), (rhs, rhs))))
            pivot = rng.randrange(3)
            t = eliminate(Row, r, q, dict(r.a)[pivot], dict(q.a)[pivot])
            self.assertNotIn(pivot, dict(t.a))
            for w in worlds:
                if q.holds(w):
                    self.assertEqual(t.holds(w), r.holds(w))

    def test_substitution_uses_only_retained_premises(self):
        q = eq({0: 1, 1: 1, 2: 1}, 15)
        r = eq({0: 5, 1: 2, 2: 1}, 51)
        widths = {i: 15 for i in range(3)}
        no_history = lambda i: ()
        result = dict(substitute_rows((q, r), no_history, widths))
        self.assertEqual(result, {1: eq({0: 3, 2: -1}, 21)})
        self.assertFalse(dict(substitute_rows((None, r), no_history, widths)))
        self.assertEqual(dict(substitute_rows((r,), lambda i: (q,), widths)), {0: result[1]})
        for budget in (0, 1, 10, 100, 30000):
            changes = dict(substitute_rows((q, r), no_history, widths, work=budget))
            for w in product(range(16), repeat=3):
                self.assertEqual(
                    q.holds(w) and r.holds(w),
                    all(changes.get(i, row).holds(w) for i, row in enumerate((q, r))),
                )

    def test_substitution_preserves_entire_ordered_conjunction(self):
        rng = Random(820)
        worlds = tuple(product(range(-2, 3), repeat=4))
        for _ in range(100):
            witness = rng.choice(worlds)
            rows = []
            for j in range(5):
                a = {i: rng.choice((-4, -2, -1, 1, 2, 4)) for i in range(4)}
                rhs = sum(a[i] * witness[i] for i in a)
                rows.append(Row.make(a, rhs, rhs if j < 3 else None))
            changes = dict(substitute_rows(rows, lambda i: (), {i: 4 for i in range(4)}))
            for w in worlds:
                self.assertEqual(
                    all(r.holds(w) for r in rows),
                    all(changes.get(i, r).holds(w) for i, r in enumerate(rows)),
                )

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
                rhs = sum(a[i] * witness[i] for i in a)
                rows.append(eq(a, rhs))
            entries = [Entry(r) for r in rows]
            mask, _ = prune(entries, (True,) * len(rows), ())
            projected, _ = project_equalities(rows, {1})
            for w in worlds:
                feasible = all(r.holds(w) for r in rows)
                self.assertEqual(feasible, all(r.holds(w) for r, k in zip(rows, mask) if k))
                if feasible:
                    self.assertTrue(all(r.holds(w) for r, _ in projected))
            self.assertTrue(all(i != 1 for r, _ in projected for i, _ in r.a))


if __name__ == "__main__":
    unittest.main()


def test_oversized_substitution_witness_is_rejected_before_hashing():
    class NoHash(tuple):
        def __hash__(self):
            raise AssertionError("hashed an oversized substitution witness")

    oversized = Row(NoHash((i, 1) for i in range(1000)), 0, 0)
    witness = Row.make({0: 1, 1: 1}, lo=2, hi=2)
    row = Row.make({0: 2, 1: 2, 2: 1}, hi=5)
    widths = {0: 4, 1: 4, 2: 4}
    expected = list(substitute_rows((row,), lambda _: (witness,), widths))
    assert expected
    assert list(substitute_rows((row,), lambda _: (oversized, witness), widths)) == expected

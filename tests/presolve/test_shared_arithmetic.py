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
                self.assertEqual(
                    (lo is None or lo <= a * x) and (hi is None or a * x <= hi),
                    (l is None or l <= x) and (h is None or x <= h),
                )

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
                expected = tuple(
                    v
                    for v in values
                    if (lo is None or v >= lo)
                    and (hi is None or v <= hi)
                    and (support is None or v in support)
                )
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
        pending = (((2, 3), None), ((0, 1), None))
        atoms = {0}
        _, selected, atoms, _, _ = facts._connected(atoms, 0, 0, 100, pending)
        self.assertEqual(atoms, {0, 1, 2, 3})
        self.assertEqual(set(selected), {((0, 1), None), ((1, 2), None), ((2, 3), None)})
        for budget in range(50):
            atoms = {0}
            _, selected, atoms, _, work = facts._connected(atoms, 0, 0, budget, pending)
            self.assertLessEqual(work, budget)
            self.assertTrue(all(set(v) <= atoms for v, _ in selected))
        plan = facts.plan(
            [Entry(Row.make({0: 1}, 0, 0))], Policy(finite=True), pending_relations=pending
        )
        self.assertFalse(plan.conflict)
        self.assertEqual([plan.narrowed[i].lo for i in range(4)], [0, 1, 0, 1])
        self.assertEqual([plan.narrowed[i].hi for i in range(4)], [0, 1, 0, 1])
        self.assertEqual(facts.relations, [((1, 2), None)])
        self.assertEqual(facts.domains, [Domain(0, 1)] * 4)

    def test_mixed_relation_records_keep_pending_scope_and_order(self):
        facts = Facts()
        for _ in range(5):
            facts.atom(Domain(0, 3))
        facts.record_distinct((0, 1))
        facts.record_table(1, 2, ((0, 0), (1, 2)))
        facts.record_distinct((2, 3))
        before = tuple(facts.relations)
        _, relations, atoms, _, work = facts._connected({1}, 0, 0, 100, (((3, 4), None),))
        self.assertEqual(
            relations, [((0, 1), None), ((1, 2), ((0, 0), (1, 2))), ((2, 3), None), ((3, 4), None)]
        )
        self.assertEqual(tuple(facts.relations), before)
        for limit in range(25):
            atoms = {1}
            _, relations, atoms, _, work = facts._connected(atoms, 0, 0, limit, (((3, 4), None),))
            self.assertLessEqual(work, limit)
            self.assertTrue(all(set(members) <= atoms for members, _ in relations))
        self.assertEqual(tuple(facts.relations), before)

    def test_relation_index_deduplicates_without_reordering(self):
        facts = Facts()
        for _ in range(3):
            facts.atom(Domain(0, 4))
        facts.record_distinct((0, 1))
        facts.record_table(0, 2, ((0, 1), (2, 3)))
        epoch = facts.epoch
        facts.record_distinct((0, 1))
        facts.record_table(0, 2, ((0, 1), (2, 3)))
        self.assertEqual(facts.epoch, epoch)
        self.assertEqual(facts._relation_incidence[0], [0, 1])
        self.assertEqual(len(facts.relations), 2)

    def test_structural_implication_is_directional_and_bounded(self):
        from _presolve_test_target.queries import relation_implies, subsume_globals
        from _presolve_test_target.kernels import Incidence

        parent = ((0, 1, 2), None)
        child = ((1, 0), None)
        table = ((2, 0, 1), ((0, 1, 2), (2, 0, 1)))
        projection = ((1, 2), ((2, 0), (1, 2)))
        self.assertTrue(relation_implies(parent, child, lambda n: None))
        self.assertFalse(relation_implies(child, parent, lambda n: None))
        self.assertTrue(relation_implies(table, projection, lambda n: None))
        self.assertTrue(relation_implies(table, parent, lambda n: None))
        self.assertFalse(relation_implies(parent, table, lambda n: None))
        for work in range(100):
            index = Incidence()
            candidates = [
                (0, True, (), (child,)),
                (1, False, (), (parent,)),
                (2, True, (), (parent,)),
            ]
            dropped, _, used = subsume_globals(candidates, index, work)
            self.assertNotIn(1, dropped)
            self.assertLessEqual(used, work)
            self.assertEqual(index.items, [])
        self.assertEqual(subsume_globals(candidates, index, 100)[0], [2, 0])

    def test_table_is_a_retained_affine_witness(self):
        from _presolve_test_target.queries import subsume_globals
        from _presolve_test_target.kernels import Incidence

        relation = ((0, 1, 2), ((0, 3, 1), (1, 2, 2), (2, 1, 0)))
        candidates = [(3, True, (), (relation,))]
        es = [
            Entry(Row.make({0: 1, 1: 1}, 3, 3)),
            Entry(Row.make({0: 1, 1: 1}, hi=2)),
            Entry(Row.make({0: 1, 3: 1}, hi=3)),
        ]
        for work in range(100):
            cp, arithmetic, used = subsume_globals(candidates, Incidence(), work, entries=es)
            self.assertFalse(cp)
            self.assertTrue(set(arithmetic) <= {0})
            self.assertLessEqual(used, work)
        self.assertEqual(subsume_globals(candidates, Incidence(), 20000, entries=es)[1], [0])

    def test_combined_activity_certificates_require_complete_cover(self):
        from _presolve_test_target.queries import AffineWitness
        from _presolve_test_target.kernels import Incidence, Budget

        index = Incidence()
        for members, rows in [
            ((0, 1), ((0, 3), (1, 2), (2, 1))),
            ((2, 3), ((0, 2), (1, 1), (2, 0))),
        ]:
            index.add((members, rows), members)
        q = AffineWitness(Budget(20000))
        self.assertTrue(q.implies(Row.make({0: 1, 1: 1, 2: 1, 3: 1}, 5, 5), indexes=(index,)))
        self.assertFalse(
            q.implies(Row.make({0: 1, 1: 1, 2: 1, 3: 1, 4: 1}, hi=5), indexes=(index,))
        )
        self.assertFalse(q.implies(Row.make({0: 1, 1: 1, 2: 1, 3: 1}, hi=4), indexes=(index,)))
        # Substitute x4=x0, then obtain a complete table certificate.
        q.add(Row.make({0: 1, 4: -1}, 0, 0))
        extra = Incidence()
        extra.add(((4, 1), ((0, 3), (1, 2), (2, 1))), (4, 1))
        self.assertTrue(q.implies(Row.make({0: 1, 1: 1}, 3, 3), indexes=(extra,)))

    def test_complete_table_can_supersede_partial_activity_cover(self):
        from _presolve_test_target.queries import AffineWitness
        from _presolve_test_target.kernels import Incidence, Budget

        index = Incidence()
        # Greedy projection of the two unary tables is too weak.
        for members, rows in [
            ((0,), ((0,), (1,), (2,))),
            ((1,), ((0,), (1,), (2,))),
            ((0, 1), ((0, 2), (1, 1), (2, 0))),
        ]:
            index.add((members, rows), members)
        q = AffineWitness(Budget(20000))
        self.assertTrue(q.implies(Row.make({0: 1, 1: 1}, 2, 2), indexes=(index,)))
        self.assertFalse(q.implies(Row.make({0: 1, 1: 1}, hi=1), indexes=(index,)))
        # An aliased table's columns may not be counted independently.
        alias = Incidence()
        alias.add(((0, 0), ((1, 1),)), (0,))
        self.assertFalse(q.implies(Row.make({0: 1}, 2, 2), indexes=(alias,)))

    def test_random_relation_activity_certificates(self):
        from random import Random
        from _presolve_test_target.queries import AffineWitness
        from _presolve_test_target.kernels import Incidence, Budget, Exhausted

        rng = Random(1977)
        worlds = tuple(product(range(3), repeat=5))
        proved = 0
        for trial in range(150):
            index = Incidence()
            w = rng.choice(worlds)
            for members in ((0, 1), (2, 3), (1, 3), (3, 4)):
                # Nonempty models: every relation contains a common witness.
                allowed = tuple(
                    dict.fromkeys(
                        [tuple(w[i] for i in members)]
                        + rng.sample(list(product(range(3), repeat=2)), rng.randrange(1, 9))
                    )
                )
                index.add((members, allowed), members)
            eq = Row.make({0: 1, 4: -1}, w[0] - w[4], w[0] - w[4])
            good = [
                v
                for v in worlds
                if eq.holds(v)
                and all(tuple(v[i] for i in members) in allowed for members, allowed in index.items)
            ]
            self.assertTrue(good)
            targets = []
            for _ in range(6):
                co = {
                    i: rng.choice((-2, -1, 1, 2)) for i in rng.sample(range(5), rng.randrange(1, 6))
                }
                hi = max(sum(a * v[i] for i, a in co.items()) for v in good)
                targets += [Row.make(co, hi=hi), Row.make(co, hi=hi - 1)]
            for work in (0, 15, 80, 20000):
                meter = Budget(work)
                q = AffineWitness(meter)
                try:
                    q.add(eq)
                    for target in targets:
                        if q.implies(target, indexes=(index,)):
                            proved += 1
                            self.assertTrue(all(target.holds(v) for v in good))
                except Exhausted:
                    pass
                self.assertLessEqual(meter.work, work)
        self.assertGreater(proved, 100)

    def test_structural_deletions_preserve_full_conjunction(self):
        from random import Random
        from _presolve_test_target.queries import subsume_globals
        from _presolve_test_target.kernels import Incidence

        rng = Random(827)
        worlds = tuple(product(range(3), repeat=4))

        def holds(rows, rs, w):
            return all(r.holds(w) for r in rows) and all(
                (len({w[i] for i in v}) == len(v) if p is None else tuple(w[i] for i in v) in p)
                for v, p in rs
            )

        feasible = removed = 0
        for trial in range(150):
            index = Incidence()
            prior = {}
            parent = tuple(rng.sample(range(4), 3))
            child = parent[:2]
            # Half the generated systems have a guaranteed feasible witness,
            # so equality of two empty model sets cannot mask unsafe deletion.
            witness = [rng.randrange(2) for _ in range(4)]
            for i, v in zip(parent, rng.sample(range(3), 3)):
                witness[i] = v
            if witness[3] == 2:
                other = next(i for i in parent if witness[i] == 0)
                witness[3], witness[other] = witness[other], witness[3]
            consistent = trial % 2 == 0
            offset = witness[0] - witness[1] if consistent else 0
            rows = (Row.make({0: 1, 1: -1}, offset, offset),) if rng.randrange(2) else ()
            for r in rows:
                prior[r.a] = r
            if rng.randrange(2) and (not consistent or witness[1] != witness[2]):
                index.add(((1, 2), None), (1, 2))
            entries = tuple(
                Entry(Row.make({i: 1, j: -1}, v, v))
                for i, j in (rng.sample(range(4), 2) for _ in range(3))
                for v in (witness[i] - witness[j] if consistent else 0,)
            )
            table = tuple(rng.sample(list(product(range(3), repeat=3)), rng.randrange(1, 10)))
            if consistent:
                table = tuple(dict.fromkeys((*table, tuple(witness[i] for i in parent))))
            candidates = [
                (10, True, (), ((parent, table),)),
                (11, True, (), ((child, tuple(dict.fromkeys(t[:2] for t in table))),)),
                (12, True, (), ((child, None),)),
                (13, False, (), ((parent, None),)),
                (14, True, (entries[0].row, entries[1].row), ()),
                (15, True, (entries[0].row,), ()),
            ]
            rng.shuffle(candidates)

            # A protected global has an additional, undisclosed law.
            def global_holds(c, w):
                k, exact, rr, rs = c
                return holds(rr, rs, w) and (exact or w[3] != 2)

            premise = [w for w in worlds if holds(rows, index.items, w)]
            expected = [
                w
                for w in premise
                if all(e.row.holds(w) for e in entries)
                and all(global_holds(c, w) for c in candidates)
            ]
            if consistent:
                self.assertIn(tuple(witness), expected)
            feasible += bool(expected)
            for work in (0, 15, 50, 200, 20000):
                cp, arithmetic, used = subsume_globals(
                    candidates, index, work, prior_ranges=prior, entries=entries
                )
                self.assertNotIn(13, cp)
                self.assertLessEqual(used, work)
                actual = [
                    w
                    for w in premise
                    if all(e.row.holds(w) for k, e in enumerate(entries) if k not in arithmetic)
                    and all(global_holds(c, w) for c in candidates if c[0] not in cp)
                ]
                self.assertEqual(expected, actual)
                removed += len(cp) + len(arithmetic)
        self.assertGreaterEqual(feasible, 75)
        self.assertGreater(removed, 150)

    def test_global_row_preference_uses_no_inferred_domains(self):
        from _presolve_test_target.queries import subsume_globals
        from _presolve_test_target.kernels import Incidence

        e = Row.make({0: 1, 1: -1}, 0, 0)
        rows = [
            Entry(e),
            Entry(e, label="native_global_affine"),
            Entry(Row.make({0: 1}, 0, 0)),
            Entry(e, hard=False),
        ]
        _, removed, _ = subsume_globals([(4, False, (e,), ())], Incidence(), entries=rows)
        self.assertEqual(removed, [0])

    def test_pending_global_relation_commit_is_transactional(self):
        from _presolve_test_target.session import Session

        facts = Facts()
        for _ in range(2):
            facts.atom(Domain(0, 3))
        pending = (((0, 1), ((0, 2), (1, 3))),)
        sess = Session(facts, Policy(finite=True))
        sess.post(Entry(Row.make({0: 1}, 0, 0)), None)

        def fail(plan, payloads):
            self.assertEqual(plan.narrowed[1].lo, 2)
            self.assertEqual(facts.relations, [])
            raise RuntimeError("emit failed")

        with self.assertRaises(RuntimeError):
            sess.flush(fail, pending_relations=pending)
        self.assertEqual(facts.relations, [])
        self.assertTrue(sess.poisoned)
        sess = Session(facts, Policy(finite=True))
        sess.post(Entry(Row.make({0: 1}, 0, 0)), None)
        sess.flush(lambda plan, payloads: None, pending_relations=pending)
        self.assertEqual(facts.relations, list(pending))
        self.assertEqual(facts.domains[1].lo, 2)

    def test_connected_history_crosses_alternating_fact_families(self):
        facts = Facts()
        for _ in range(6):
            facts.atom(Domain(0, 4))
        facts.record_table(0, 1, ((0, 1), (1, 3)))
        facts.record_committed(Row.make({1: 1, 2: -1}, 0, 0))
        facts.record_table(2, 3, ((1, 2), (3, 4)))
        facts.record_committed(Row.make({3: 1, 4: -1}, 0, 0))
        facts.record_table(4, 5, ((2, 0), (4, 1)))
        plan = facts.plan([Entry(Row.make({0: 1}, 0, 0))], Policy(finite=True, algebra=True))
        self.assertFalse(plan.conflict)
        self.assertEqual([plan.narrowed[i].lo for i in range(6)], [0, 1, 1, 2, 2, 0])
        self.assertEqual([plan.narrowed[i].hi for i in range(6)], [0, 1, 1, 2, 2, 0])
        self.assertEqual(facts.domains, [Domain(0, 4)] * 6)
        for limit in range(50):
            seeds = {0}
            rows, relations, atoms, rw, fw = facts._connected(seeds, 10, limit, limit)
            self.assertEqual(seeds, {0})
            self.assertLessEqual(rw, limit)
            self.assertLessEqual(fw, limit)
            self.assertEqual(len(rows), len(set(rows)))
            self.assertEqual(len(relations), len(set(relations)))
            self.assertTrue(all(set(i for i, _ in e.row.a) <= atoms for e in rows))
            self.assertTrue(all(set(v) <= atoms for v, _ in relations))

    def test_random_mixed_history_preserves_every_feasible_assignment(self):
        from random import Random
        from test_arithmetic import assert_sound

        rng = Random(826)
        worlds = tuple(product(range(3), repeat=5))
        for _ in range(100):
            history = []
            relations = []
            for _ in range(3):
                i, j = rng.sample(range(5), 2)
                history.append(Row.make({i: 1, j: rng.choice((-1, 1))}, hi=rng.randrange(-2, 5)))
                i, j = rng.sample(range(5), 2)
                allowed = tuple(rng.sample(list(product(range(3), repeat=2)), rng.randrange(1, 10)))
                relations.append(((i, j), allowed))
            row = Row.make({rng.randrange(5): 1}, 1, 1)
            good = [
                w
                for w in worlds
                if row.holds(w)
                and all(r.holds(w) for r in history)
                and all(tuple(w[i] for i in v) in p for v, p in relations)
            ]
            for work in (0, 20, 200, 5000):
                facts = Facts()
                for _ in range(5):
                    facts.atom(Domain(0, 2))
                for r in history:
                    facts.record_committed(r)
                for members, allowed in relations[:2]:
                    facts.record_relation(members, allowed)
                before = (
                    facts.epoch,
                    tuple(facts.rows),
                    tuple(facts.relations),
                    tuple(facts.domains),
                )
                plan = facts.plan(
                    [Entry(row)],
                    Policy(finite=True, algebra=True, work=work),
                    pending_relations=tuple(relations[2:]),
                )
                assert_sound(
                    self,
                    [plan.narrowed.get(i, d) for i, d in enumerate(facts.domains)],
                    plan.conflict,
                    good,
                )
                self.assertEqual(
                    before,
                    (facts.epoch, tuple(facts.rows), tuple(facts.relations), tuple(facts.domains)),
                )
                if not plan.conflict:
                    facts.commit(plan)
                    assert_sound(self, facts.domains, False, good)

    def test_relation_selection_independent_of_unrelated_history(self):
        facts = Facts()
        for _ in range(1004):
            facts.atom(Domain(0, 3))
        for i in range(4, 1004, 2):
            facts.record_table(i, i + 1, ((0, 0),))
            facts.record_distinct((i, i + 1))
        facts.record_table(0, 1, ((0, 0), (1, 2)))
        facts.record_distinct((1, 2))
        facts.record_table(2, 3, ((0, 0), (1, 1)))
        selected = {0}
        _, relations, selected, _, work = facts._connected(selected, 0, 0, 50)
        self.assertEqual(selected, {0, 1, 2, 3})
        self.assertEqual([v for v, p in relations if p is not None], [(0, 1), (2, 3)])
        self.assertEqual([v for v, p in relations if p is None], [(1, 2)])
        self.assertLess(work, 50)
        for budget in range(15):
            atoms = {0}
            _, relations, atoms, _, work = facts._connected(atoms, 0, 0, budget)
            self.assertLessEqual(work, budget)
            self.assertTrue(all(set(v) <= atoms for v, _ in relations))
        plan = facts.plan([Entry(Row.make({0: 1}, 1, 1))], Policy(finite=True))
        self.assertFalse(plan.conflict)
        self.assertEqual(plan.narrowed[1].lo, 2)


if __name__ == "__main__":
    unittest.main()

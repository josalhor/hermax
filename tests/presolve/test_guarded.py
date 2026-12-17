"""Fast deterministic tests for scoped guard intake and bounded selection."""

import unittest
from itertools import product
from types import SimpleNamespace

from test_arithmetic import infer, Domain, eq
from _presolve_test_target.guarded import AnalysisPolicy
from _presolve_test_target.guarded import GuardedIndex


def entry(row, guard=None):
    return SimpleNamespace(row=row, guard=guard, hard=guard is None)


class GuardedTests(unittest.TestCase):
    def setUp(self):
        # x > 0, y in [-5, 5], signed exactly-one guards 3, -4, 5.
        self.guards = ((2, 1), (3, 0), (4, 1))
        self.rows = (eq({0: 1, 1: -1}, 0), eq({0: 1, 1: 1}, 0), eq({1: 1}, 0))
        self.group = (3, -4, 5)
        self.resolve = lambda lit: (abs(lit) - 1, int(lit > 0))
        self.groups_for = lambda guard: (self.group,) if guard in self.guards else ()

    def test_complete_native_shapes_and_eager_overlay(self):
        index = GuardedIndex()
        for i in range(2):
            index.record(self.guards[i], self.rows[i])
        self.assertFalse(index.select([], self.groups_for, self.resolve, work=1000).groups)
        pending = [entry(self.rows[2], self.guards[2]), entry(eq({0: 1, 1: 1}, 0))]
        selection = index.select(pending, self.groups_for, self.resolve, work=1000)
        self.assertEqual(selection.groups, (self.guards,))
        self.assertEqual(len(selection.rows), 3)
        self.assertEqual(len(index.rows), 2)  # planning cannot commit anything
        domains = [Domain(1, 5), Domain(-5, 5)] + [Domain(0, 1)] * 3
        result = infer(
            domains,
            [pending[-1].row],
            eos=selection.groups,
            guarded=selection.rows,
            policy=AnalysisPolicy(cover=False, lattice=False),
        )
        self.assertFalse(result.conflict)
        self.assertGreater(result.stats.get("partition_blocks", 0), 0)
        self.assertEqual(tuple(d.lo for d in result.domains[2:]), (0, 0, 0))
        self.assertEqual(tuple(d.hi for d in result.domains[2:]), (0, 0, 0))
        for w in product(range(1, 6), range(-5, 6), (0, 1), (0, 1), (0, 1)):
            if sum(w[i] == v for i, v in self.guards) != 1 or not pending[-1].row.holds(w):
                continue
            if all(w[i] != v or r.holds(w) for (i, v), r in zip(self.guards, self.rows)):
                self.assertTrue(all(d.contains(x) for d, x in zip(result.domains, w)))
        index.record(self.guards[2], self.rows[2])
        again = index.select([pending[-1]], self.groups_for, self.resolve, work=1000)
        self.assertEqual(again.groups, selection.groups)
        self.assertEqual(set(again.rows), set(selection.rows))

    def test_missing_case_and_work_exhaustion(self):
        index = GuardedIndex()
        index.record(self.guards[0], self.rows[0])
        entries = [entry(self.rows[1], self.guards[1]), entry(eq({0: 1}, 1))]
        self.assertFalse(index.select(entries, self.groups_for, self.resolve, work=1000).groups)
        entries.append(entry(self.rows[2], self.guards[2]))
        for work in range(60):
            result = index.select(entries, self.groups_for, self.resolve, work=work)
            self.assertLessEqual(result.work, work)
            if result.groups:
                self.assertEqual(len(result.rows), 3)
        self.assertEqual(len(index.rows), 1)

    def test_incident_only_and_duplicate_commit(self):
        index = GuardedIndex()
        for g, row in zip(self.guards, self.rows):
            index.record(g, row)
            index.record(g, row)
        self.assertEqual(len(index.rows), 3)
        # Thousands of unrelated rows must not increase selection work.
        entries = [entry(eq({0: 1}, 1))]
        before = index.select(entries, self.groups_for, self.resolve, work=1000)
        for i in range(1000):
            index.record((10000 + i, 1), eq({20000 + i: 1}, 0))
        after = index.select(entries, self.groups_for, self.resolve, work=1000)
        self.assertEqual(before, after)

    def test_planner_and_session_use_same_passes_in_both_schedules(self):
        from _presolve_test_target.planner import Entry, Facts, Policy
        from _presolve_test_target.session import Session

        for eager in (False, True):
            facts = Facts()
            for d in [Domain(1, 5), Domain(-5, 5)] + [Domain(0, 1)] * 3:
                facts.atom(d)
            policy = Policy(guarded_partitions=True, algebra=True, finite=True)
            session = Session(facts, policy, eager=eager)

            def flush():
                selection = facts.guarded.select(
                    (e for e, _ in session.pending), self.groups_for, self.resolve, work=500
                )
                return session.flush(
                    lambda plan, payloads: None,
                    exact_one_groups=selection.groups,
                    guarded_rows=selection.rows,
                )

            for guard, row in zip(self.guards, self.rows):
                session.post(Entry(row, hard=False, guard=guard), None)
                if eager:
                    flush()
            session.post(Entry(eq({0: 1, 1: 1}, 0)), None)
            plan = flush()
            self.assertFalse(plan.conflict)
            self.assertEqual(len(facts.guarded.rows), 3)
            self.assertTrue(all(d.lo == d.hi == 0 for d in facts.domains[2:]))
            self.assertGreater(plan.stats.get("analysis_partition_blocks", 0), 0)

    def test_guarded_history_not_published_on_emission_failure(self):
        from _presolve_test_target.planner import Entry, Facts, Policy
        from _presolve_test_target.session import Session

        facts = Facts()
        for d in [Domain(1, 5), Domain(-5, 5)] + [Domain(0, 1)] * 3:
            facts.atom(d)
        session = Session(facts, Policy(guarded_partitions=True))
        session.post(Entry(self.rows[0], hard=False, guard=self.guards[0]), None)

        def fail(plan, payloads):
            raise RuntimeError("emitter failed")

        with self.assertRaises(RuntimeError):
            session.flush(fail)
        self.assertTrue(session.poisoned)
        self.assertFalse(facts.guarded.rows)

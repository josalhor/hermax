"""Pure planner/session contracts; no SAT solver needed."""

import unittest

from test_arithmetic import ask, Domain, Row, eq
from _presolve_test_target.planner import Entry, Facts, Policy
from _presolve_test_target.session import Session
from _presolve_test_target.kernels import Budget, Cardinality


class PlannerTests(unittest.TestCase):
    def test_scoped_rows_are_not_learned_and_commit_is_explicit(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        hard = Entry(Row.make({x: 1}, hi=3))
        scoped = Entry(eq({x: 1}, 5), hard=False, label="scoped")
        before = tuple(facts.domains)
        plan = facts.plan([hard, scoped], Policy())
        self.assertFalse(plan.conflict)
        self.assertTrue(plan.keep[1])
        self.assertEqual(tuple(facts.domains), before)
        self.assertEqual(ask(facts, hard.row), "UNKNOWN")
        facts.commit(plan)
        self.assertEqual(ask(facts, hard.row), "TRUE")
        self.assertEqual(ask(facts, scoped.row), "FALSE")
        with self.assertRaises(RuntimeError):
            facts.commit(plan)

    def test_session_failure_poisoning_and_successful_commit(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        entry = Entry(Row.make({x: 1}, hi=2))
        session = Session(facts)
        session.post(entry, "payload")
        seen = []

        def emit(plan, payloads):
            self.assertEqual(ask(facts, entry.row), "UNKNOWN")
            self.assertEqual(payloads, ("payload",))
            seen.append(plan)

        session.flush(emit)
        self.assertEqual(len(seen), 1)
        self.assertEqual(ask(facts, entry.row), "TRUE")
        self.assertIsNone(session.flush(emit))
        session.post(Entry(eq({x: 1}, 1)), None)

        def fail(plan, payloads):
            raise RuntimeError("simulated partial emission")

        with self.assertRaisesRegex(RuntimeError, "partial emission"):
            session.flush(fail)
        self.assertTrue(session.poisoned)
        with self.assertRaises(RuntimeError):
            session.flush(emit)
        self.assertEqual(ask(facts, eq({x: 1}, 1)), "UNKNOWN")

    def test_plan_is_bound_to_its_fact_database(self):
        a, b = Facts(), Facts()
        for f in (a, b):
            f.atom(Domain(0, 3))
        p = a.plan([Entry(eq({0: 1}, 1))])
        with self.assertRaises(RuntimeError):
            b.commit(p)
        with self.assertRaises(TypeError):
            p.narrowed[0] = Domain(3, 3)
        with self.assertRaises(TypeError):
            p.clipped[0] = Domain(3, 3)
        a.commit(p)
        a.record_domain(0, Domain(0, 3))
        self.assertEqual(a.domains[0], Domain(1, 1))
        self.assertEqual(b.domains[0], Domain(0, 3))

    def test_plan_owns_pending_relations_even_on_budget_exit(self):
        for work in (0, 5, 10000):
            facts = Facts()
            for _ in range(2):
                facts.atom(Domain(0, 3))
            relation = ((0, 1), ((0, 2), (1, 3)))
            plan = facts.plan(
                [Entry(eq({0: 1}, 0))],
                Policy(work=work, finite=True),
                pending_relations=(relation,),
            )
            self.assertEqual(plan.relations, (relation,))
            self.assertEqual(facts.relations, [])
            facts.commit(plan)
            self.assertEqual(facts.relations, [relation])
            with self.assertRaises(RuntimeError):
                facts.commit(plan)

    def test_large_batch_local_proofs_preserve_scopes_and_budget(self):
        facts = Facts()
        for _ in range(3):
            facts.atom(Domain(0, 5))
        r = Row.make({0: 1, 1: 1}, hi=10)
        nontrivial = Entry(Row.make({0: 1, 1: 1}, hi=7))
        scoped = Entry(r, hard=False, guard=(2, 1))
        labeled = Entry(r, label="native_global_affine")
        es = [Entry(r), nontrivial, scoped, labeled]
        policy = Policy(work=100, max_terms=1, prune_inequalities=True)
        p = facts.plan(es, policy)
        self.assertEqual(p.keep, (False, True, True, True))
        self.assertLessEqual(p.stats["inequality_work"], 25)
        self.assertEqual(
            facts.plan(es, Policy(work=0, max_terms=1, prune_inequalities=True)).keep, (True,) * 4
        )
        self.assertEqual(facts.plan(es, policy, eager=True).keep, (True,) * 4)
        self.assertTrue(facts.plan([Entry(Row.make({0: 1, 1: 1}, lo=11))], policy).conflict)
        self.assertFalse(facts.inconsistent)
        facts.record_committed(nontrivial.row)
        self.assertEqual(facts.plan([Entry(Row.make({0: 1, 1: 1}, hi=8))], policy).keep, (False,))

    def test_projection_does_not_scan_unrelated_internal_history(self):
        class NoHistoryScan(set):
            def __iter__(self):
                raise AssertionError("scanned historical internal atoms")

        facts = Facts()
        for _ in range(1000):
            facts.record_internal(facts.atom(Domain(0, 1)))
        x, y, z = (facts.atom(Domain(0, 10)) for _ in range(3))
        facts.record_internal(y)
        facts.internal = NoHistoryScan(facts.internal)
        plan = facts.plan(
            [Entry(eq({x: 1, y: 1}, 5)), Entry(eq({y: 1, z: 1}, 6))],
            Policy(projection=True, algebra=True),
        )
        self.assertFalse(plan.conflict)
        self.assertIn(eq({x: 1, z: -1}, -1), plan.derived)

    def test_committed_occurrence_lookup_hashes_relation_once(self):
        class CountedMembers(tuple):
            calls = 0

            def __hash__(self):
                type(self).calls += 1
                return super().__hash__()

        facts = Facts()
        members = CountedMembers(facts.atom(Domain(0, 1)) for _ in range(1000))
        count = facts.atom(Domain(0, len(members)))
        relation = (CountedMembers((*members, count)), Cardinality((1,)))
        facts.record_relation(*relation)
        owners = {i: (i,) for i in members}
        entries = [Entry(Row.make(((i, 1) for i in members), lo=1, hi=1))]
        CountedMembers.calls = 0
        meter = Budget(5000)
        self.assertEqual(
            tuple(facts._committed_occurrences(entries, (), owners, meter)), (relation,)
        )
        self.assertLessEqual(CountedMembers.calls, 2)
        self.assertEqual(meter.work, 3001)
        # Pending relations must still suppress the same committed witness.
        self.assertEqual(
            tuple(facts._committed_occurrences(entries, (relation,), owners, Budget(5000))), ()
        )

    def test_zero_budget_keeps_hard_semantics(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        row = Row.make({x: 1}, hi=2)
        plan = facts.plan([Entry(row)], Policy(work=0, graph_work=0))
        self.assertFalse(plan.conflict)
        self.assertEqual(plan.keep, (True,))
        facts.commit(plan)
        self.assertEqual(ask(facts, row), "TRUE")


if __name__ == "__main__":
    unittest.main()

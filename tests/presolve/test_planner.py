"""Pure planner/session contracts; no SAT solver needed."""
import unittest

from test_arithmetic import Domain, Row, eq
from _presolve_test_target.planner import Entry, Facts, Policy
from _presolve_test_target.session import Session


class PlannerTests(unittest.TestCase):
    def test_scoped_rows_are_not_learned_and_commit_is_explicit(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        hard = Entry(Row.make({x: 1}, hi=3))
        scoped = Entry(eq({x: 1}, 5), hard=False, label='scoped')
        before = tuple(facts.domains)
        plan = facts.plan([hard, scoped], Policy())
        self.assertFalse(plan.conflict)
        self.assertTrue(plan.keep[1])
        self.assertEqual(tuple(facts.domains), before)
        self.assertEqual(facts.ask(hard.row), 'UNKNOWN')
        facts.commit(plan)
        self.assertEqual(facts.ask(hard.row), 'TRUE')
        self.assertEqual(facts.ask(scoped.row), 'FALSE')
        with self.assertRaises(RuntimeError):
            facts.commit(plan)

    def test_session_failure_poisoning_and_successful_commit(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        entry = Entry(Row.make({x: 1}, hi=2))
        session = Session(facts)
        session.post(entry, 'payload')
        seen = []
        def emit(plan, payloads):
            self.assertEqual(facts.ask(entry.row), 'UNKNOWN')
            self.assertEqual(payloads, ('payload',))
            seen.append(plan)
        session.flush(emit)
        self.assertEqual(len(seen), 1)
        self.assertEqual(facts.ask(entry.row), 'TRUE')
        self.assertIsNone(session.flush(emit))
        session.post(Entry(eq({x: 1}, 1)), None)
        def fail(plan, payloads):
            raise RuntimeError('simulated partial emission')
        with self.assertRaisesRegex(RuntimeError, 'partial emission'):
            session.flush(fail)
        self.assertTrue(session.poisoned)
        with self.assertRaises(RuntimeError):
            session.flush(emit)
        self.assertEqual(facts.ask(eq({x: 1}, 1)), 'UNKNOWN')

    def test_zero_budget_keeps_hard_semantics(self):
        facts = Facts()
        x = facts.atom(Domain(0, 5))
        row = Row.make({x: 1}, hi=2)
        plan = facts.plan([Entry(row)], Policy(work=0, graph_work=0))
        self.assertFalse(plan.conflict)
        self.assertEqual(plan.keep, (True,))
        facts.commit(plan)
        self.assertEqual(facts.ask(row), 'TRUE')


if __name__ == '__main__':
    unittest.main()

from hermax.core.formula_journal import FormulaJournal
from hermax.core.ipamir_solver_interface import IPAMIRSolver
from hermax.core.native_oneshot_worker import LoandraWorker
from hermax.internal._clause_storage import ClauseStorage
from hermax.internal.solver_worker_main import _load_formula


class _WorkerProbeSolver:
    add_clauses = IPAMIRSolver.add_clauses

    def __init__(self):
        self.calls = []

    def new_var(self):
        self.calls.append(("new_var",))

    def add_clause(self, clause, weight=None):
        self.calls.append(("add_clause", list(clause), weight))

    def set_soft(self, lit, weight):
        self.calls.append(("set_soft", lit, weight))


def _journal():
    journal = FormulaJournal()
    journal.add_hard([1, -2])
    journal.set_soft(1, 3)
    journal.add_soft_nonunit([1, 2], 4)
    return journal


def test_worker_loads_the_whole_formula_in_order():
    solver = _WorkerProbeSolver()
    _load_formula(solver, _journal())
    assert solver.calls == [
        ("new_var",),
        ("new_var",),
        ("add_clause", [1, -2], None),
        ("set_soft", 1, 3),
        ("add_clause", [1, 2], 4),
    ]


def test_worker_uses_bulk_handoff_for_native_hards():
    class BulkSolver(_WorkerProbeSolver):
        def add_clauses(self, clauses):
            assert isinstance(clauses, ClauseStorage)
            self.calls.append(("bulk_hards", clauses.to_lists()))

    solver = BulkSolver()
    _load_formula(solver, _journal())
    assert ("bulk_hards", [[1, -2]]) in solver.calls


def test_worker_supports_backends_that_allocate_variables_on_demand():
    class LazySolver(_WorkerProbeSolver):
        def new_var(self):
            raise NotImplementedError("Variables are allocated when clauses are added.")

    solver = LazySolver()
    _load_formula(solver, _journal())
    assert solver.calls[0] == ("add_clause", [1, -2], None)


def test_native_workers_keep_one_copy_of_the_formula():
    solver, journal = LoandraWorker(), _journal()
    _load_formula(solver, journal)
    assert solver._journal is journal

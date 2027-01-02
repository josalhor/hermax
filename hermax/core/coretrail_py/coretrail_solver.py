from __future__ import annotations

import importlib
import importlib.util
import math
import os
from typing import Iterator, List, Optional
from itertools import chain

from hermax.internal._clause_storage import ClauseStorage

from hermax.formula import WCNF

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.core.time_limits import validate_time_limit
from hermax.core.utils import extract_wcnf_data, normalize_wcnf_formula, merged_wcnf_soft_units

_MAX_I32 = (1 << 31) - 1
_MAX_I64 = (1 << 63) - 1


class CoreTrailSolver(IPAMIRSolver):
    """Thin IPAMIR adapter for the native resumable CoreTrail backend.

    All state, including the variable count and the last result, belongs to the
    native solver. ``solver`` is its handle, or ``None`` after :meth:`close`.
    """

    @classmethod
    def version(cls):
        return "1.1"

    supports_float_weights = True

    @classmethod
    def is_available(cls) -> bool:
        return importlib.util.find_spec("hermax.core.coretrail_native") is not None

    def __init__(self, formula: Optional[WCNF] = None):
        self.solver = self._create_backend()
        formula = normalize_wcnf_formula(formula)
        if formula is not None:
            self._load_initial_formula(formula)

    @staticmethod
    def _create_backend():
        backend = importlib.import_module("hermax.core.coretrail_native")
        return backend.CoreTrail(
            WCNF(),
            solver="g4",
            adapt=True,
            exhaust=True,
            minz=False,
            blo="div",
            trim=0,
            full_stratified=True,
            nohard=True,
        )

    def _require_open(self) -> None:
        if self.solver is None:
            raise RuntimeError("Solver is closed")

    @property
    def num_vars(self) -> int:
        self._require_open()
        return self.solver.num_vars()

    def _normalize_lit(self, lit: int) -> int:
        if isinstance(lit, bool) or not isinstance(lit, int):
            raise ValueError("Literal must be an integer.")
        if lit == 0:
            raise ValueError("Literal 0 is invalid.")
        if abs(lit) > _MAX_I32:
            raise OverflowError(f"Literal exceeds CoreTrail's int32 range: {lit}")
        return int(lit)

    @staticmethod
    def _normalize_positive_weight(weight):
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
            raise ValueError("Weight must be a positive integer or finite float.")
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if isinstance(weight, int) and weight > _MAX_I64:
            raise OverflowError(f"Weight exceeds CoreTrail's int64 range: {weight}")
        return weight

    @staticmethod
    def _normalize_nonnegative_weight(weight):
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
            raise ValueError("Weight must be a non-negative integer or finite float.")
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if isinstance(weight, int) and weight > _MAX_I64:
            raise OverflowError(f"Weight exceeds CoreTrail's int64 range: {weight}")
        return weight

    def _normalize_clause(self, clause: List[int]) -> List[int]:
        if not isinstance(clause, list):
            raise ValueError("Clause must be a list.")
        return [self._normalize_lit(lit) for lit in clause]

    def _normalize_assumptions(self, assumptions: Optional[List[int]]) -> List[int]:
        return [self._normalize_lit(lit) for lit in assumptions] if assumptions else []

    def _load_initial_formula(self, formula: WCNF) -> None:
        data = extract_wcnf_data(formula)
        bulk_hards = getattr(self.solver, "_add_hard_packed", None)
        native_hards = isinstance(data.hard, ClauseStorage) and callable(bulk_hards)
        max_var = max(data.num_vars, data.hard.max_var if native_hards else 0)
        hards_to_validate = () if native_hards else data.hard
        for clause in chain(hards_to_validate, (cl for cl, _ in data.soft)):
            for lit in clause:
                max_var = max(max_var, abs(self._normalize_lit(lit)))
        if max_var > _MAX_I32:
            raise OverflowError("Variable count exceeds CoreTrail's int32 range.")
        self.solver.reserve_vars(max_var)
        self.add_clauses(data.hard)
        for clause, weight in merged_wcnf_soft_units(data.soft):
            if not clause:
                raise ValueError("Invalid empty soft clause in WCNF.")
            if len(clause) == 1:
                self.add_soft_unit(clause[0], weight)
            else:
                relax = self.add_soft_relaxed(list(clause), weight, self.new_var())
                self.solver.register_relaxation(relax, clause)

    def new_var(self) -> int:
        self._require_open()
        return self.solver.new_var()

    def add_clause(self, clause: List[int]) -> None:
        self._require_open()
        self.solver.add_clause(self._normalize_clause(clause))

    def add_clauses(self, clauses) -> None:
        self._require_open()
        bulk = getattr(self.solver, "_add_hard_packed", None)
        if isinstance(clauses, ClauseStorage) and callable(bulk):
            max_var = clauses.max_var
            if max_var > _MAX_I32:
                raise OverflowError("Literal exceeds CoreTrail's int32 range.")
            bulk(clauses._storage)
        else:
            super().add_clauses(clauses)

    def set_soft(self, lit: int, weight: int | float) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        w = self._normalize_nonnegative_weight(weight)
        self.solver.set_soft(ilit, w)

    def add_soft_unit(self, lit: int, weight: int) -> None:
        self.set_soft(lit, self._normalize_positive_weight(weight))

    def flush(self) -> None:
        self._require_open()
        self.solver.flush()

    def solve(self, assumptions=None, raise_on_abnormal=False, time_limit=None) -> bool:
        self._require_open()
        limit = validate_time_limit(time_limit)
        assumps = self._normalize_assumptions(assumptions)
        self.solver.solve(assumptions=assumps, time_limit=limit)
        status = self.get_status()
        if raise_on_abnormal and status in (SolveStatus.INTERRUPTED, SolveStatus.ERROR):
            raise RuntimeError(f"Solver terminated with abnormal status: {status.name}")
        return is_feasible(status)

    def enumerate(self, block: int = 0, assumptions=None) -> Iterator[List[int]]:
        """Enumerate solutions from best to worst.

        Returns an iterator over models. :meth:`get_cost` gives the cost of the
        model reported last.

        Solutions are blocked only within this enumeration. The solver can be
        used normally afterwards, also if the iteration stops early, and a new
        enumeration starts again from the best solution.

        If the iteration is stopped from outside, :meth:`get_status` is
        ``INTERRUPTED`` or ``INTERRUPTED_SAT``; once there are no more
        solutions, it is ``UNSAT``.

        Args:
            block: What distinguishes two solutions. ``0``: the model. ``1``:
                the satisfied soft literals, i.e. enumerate maximal satisfiable
                subsets (MSSes). ``-1``: the falsified soft literals, i.e.
                enumerate minimal correction subsets (MCSes). Soft literals of
                weight 0 are ignored.
            assumptions: Literals assumed during the enumeration.

        Example::

            solver = CoreTrail()
            solver.add_clause([-1, -2])
            solver.set_soft(1, 3)
            solver.set_soft(2, 1)
            for model in solver.enumerate():
                print(model, solver.get_cost())
            # [1, -2] 1
            # [-1, 2] 3
            # [-1, -2] 4
        """
        self._require_open()
        if isinstance(block, bool) or block not in (-1, 0, 1):
            raise ValueError("block must be -1, 0 or 1.")
        assumps = self._normalize_assumptions(None if assumptions is None else list(assumptions))
        return self._enumerate(block, assumps)

    def _enumerate(self, block: int, assumptions: List[int]) -> Iterator[List[int]]:
        self._require_open()
        # Blocking clauses apply only to calls that assume this variable.
        guard = self.solver.begin_enumeration(block != -1)
        try:
            while True:
                self._require_open()
                self.solver.solve_enumeration(guard, assumptions)
                if self.get_status() != SolveStatus.OPTIMUM:
                    return
                model = self.get_model()
                # Block now: the caller may use the solver before resuming.
                self.solver.block(block, guard)
                yield model
        finally:
            if self.solver is not None:
                self.solver.end_enumeration(guard)

    def get_status(self) -> SolveStatus:
        if self.solver is None:
            return SolveStatus.UNKNOWN
        return SolveStatus(self.solver.get_status())

    def get_cost(self) -> int | float:
        self._require_open()
        return self.solver.get_cost()

    def get_model(self) -> List[int]:
        self._require_open()
        return self.solver.get_model()

    def val(self, lit: int) -> int:
        self._require_open()
        if not is_feasible(self.get_status()):
            raise RuntimeError("No model available")
        if isinstance(lit, bool) or not isinstance(lit, int):
            raise TypeError("Literal must be an integer.")
        if lit == 0:
            raise ValueError("Literal 0 is invalid.")
        if abs(lit) > self.num_vars:
            raise ValueError("Invalid literal for val().")
        return self.solver.val(lit)

    def save(self, path) -> None:
        """Save the complete MaxSAT and SAT solver state to a file.

        The state includes the formula, learnt clauses, cores, totalizers,
        search heuristics and the last result. The solver remains usable. An
        existing file is replaced only after the new state has been written
        completely.

        If the last solve stopped at its time limit, calling :meth:`solve` after
        :meth:`load` with the same assumptions continues it. Assumptions are
        never applied implicitly: a call with other assumptions, or with none,
        is a new query that uses only the assumptions passed to it.

        Raises:
            RuntimeError: If the solver is closed or currently solving.
            OSError: If the file cannot be written.
        """
        self._require_open()
        # Resolve links so that the file they point to is replaced.
        self.solver.save(os.path.realpath(path))

    @classmethod
    def load(cls, path) -> "CoreTrailSolver":
        """Create a solver from a file written by :meth:`save`.

        Only load files from a trusted source. The checksum detects accidental
        damage, not deliberate manipulation.

        Raises:
            ValueError: If the file is damaged, is not a CoreTrail state, or has
                an unsupported format version.
            OSError: If the file cannot be read.
        """
        backend = importlib.import_module("hermax.core.coretrail_native")
        solver = cls.__new__(cls)
        solver.solver = backend.CoreTrail.load(path)
        return solver

    def signature(self) -> str:
        self._require_open()
        return str(self.solver.signature())

    def close(self) -> None:
        if self.solver is not None:
            self.solver.close()
            self.solver = None

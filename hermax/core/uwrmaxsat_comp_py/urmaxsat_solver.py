import sys
from typing import Callable, Dict, List, Optional

import hermax.core.urmaxsat_comp_py as _urmaxsat
from hermax.formula import WCNF

from hermax.core.ipamir_native_incremental_base import NativeIncrementalSolverBase
from hermax.core.ipamir_solver_interface import is_final
from hermax.internal._clause_storage import ClauseStorage


class UWrMaxSATCompSolver(NativeIncrementalSolverBase):
    """
    UWrMaxSAT (Competition version): A highly efficient MaxSAT solver,
    specifically the version 1.4 used in competitions.
    This solver provides native incremental support through the IPAMIR interface.

    It is particularly optimized for competition-style benchmarks and
    provides robust performance across a wide range of MaxSAT problems.
    """

    @classmethod
    def version(cls):
        return "1.4"

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        self.solver = _urmaxsat.UWrMaxSAT()
        self._terminate_callback: Optional[Callable[[], int]] = None
        # An interrupted backend stays interrupted, so the next solve needs a new one.
        self._interrupted = False
        # Soft variable that stands in for a missing objective in the backend.
        self._guard: Optional[int] = None
        self._hard_clauses = ClauseStorage()
        super().__init__(formula=formula, *args, **kwargs)

    def _backend_add_clause(self, clause: List[int]) -> None:
        super()._backend_add_clause(clause)
        self._hard_clauses.append(clause)

    def _backend_add_clauses(self, clauses: ClauseStorage) -> None:
        super()._backend_add_clauses(clauses)
        self._hard_clauses.extend(clauses)

    def set_soft(self, lit: int, weight: int) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        w = self._normalize_nonnegative_weight(weight)
        # On Windows/macOS, this backend overflows at the INT64_MAX edge.
        if sys.platform in {"win32", "darwin"} and int(w) >= (1 << 63) - 1:
            raise ValueError("Weight exceeds platform-safe range for UWrMaxSATComp backend.")
        self._ensure_var(abs(ilit))

        if w:
            self.solver.addClause([ilit], w)
        elif ilit in self._soft_by_lit:
            # The backend cannot remove a soft literal.
            self._rebuild_backend({k: v for k, v in self._soft_by_lit.items() if k != ilit})
        self._record_soft(ilit, w)

    def _run_solve(self, assumptions: List[int]):
        top = max(self.num_vars, max(map(abs, assumptions), default=0))
        if self._interrupted or (self._guard is not None and self._guard <= top):
            self._rebuild_backend(self._soft_by_lit)
        # Work around a backend crash on formulas without soft literals.
        if self._guard is None and not self._soft_by_lit:
            self._guard = top + 1
            self.solver.addClause([self._guard], 1)
        status, interrupt = super()._run_solve(assumptions)
        self._interrupted = not is_final(status)
        return status, interrupt

    def _read_cost(self, model: List[int]) -> int:
        # getCost() is unstable without user softs on some platforms.
        return int(self.solver.getCost()) if self._soft_by_lit else 0

    def _rebuild_backend(self, softs: Dict[int, int]) -> None:
        solver = _urmaxsat.UWrMaxSAT()
        solver.set_terminate(self._terminate_callback)
        solver.load(self.num_vars, self._hard_clauses._storage, softs)
        self.solver = solver
        self._interrupted = False
        self._guard = None

    def signature(self) -> str:
        return str(self.solver.signature())

    def close(self) -> None:
        self._hard_clauses.clear()
        super().close()

    def set_terminate(self, callback: Optional[Callable[[], int]]) -> None:
        self._require_open()
        self._terminate_callback = callback
        self.solver.set_terminate(callback)

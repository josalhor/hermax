from typing import Callable, List, Optional

import hermax.core.cashwmaxsat as cashwmaxsat
from hermax.formula import WCNF

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import is_feasible
from hermax.core.utils import run_native_solve


class CASHWMaxSATSolver(ReplayFormulaSolverBase):
    """Replay wrapper for CASHWMaxSAT backend."""

    nonunit_soft_policy = "relax"

    def __init__(
        self,
        formula: Optional[WCNF] = None,
        disable_scip: bool = True,
        *args,
        **kwargs,
    ):
        self._backend_ctor = cashwmaxsat.CASHWMaxSAT
        self._scip_disabled = bool(disable_scip)
        self._terminate_callback: Optional[Callable[[], int]] = None
        self.solver = None
        super().__init__(formula=formula, *args, **kwargs)

    def disable_scip(self) -> None:
        self._scip_disabled = True

    def _new_backend(self):
        solver = self._backend_ctor()
        if self._scip_disabled:
            solver.setNoScip()
        if self._terminate_callback is not None:
            solver.set_terminate(self._terminate_callback)
        self._load_native(solver)
        return solver

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        # Kept in self.solver while it runs, for set_terminate().
        if self.solver is None:
            self.solver = self._new_backend()
        try:
            if assumptions:
                self.solver.assume(assumptions)
            status, interrupt = run_native_solve(self.solver)
            model = None
            if is_feasible(status):
                model = self.solver.getModel(self._num_vars)
                model.extend({lit for lit in assumptions if abs(lit) > self._num_vars})
            return ReplaySolveResult(status, model, None, interrupt)
        finally:
            self.solver = None

    def signature(self) -> str:
        return self._backend_ctor.signature()

    def close(self) -> None:
        self.solver = None
        super().close()

    def set_terminate(self, callback: Optional[Callable[[], int]]) -> None:
        self._terminate_callback = callback
        self._apply_terminate_callback()

    def _apply_terminate_callback(self) -> None:
        """Apply an optional native capability at the backend boundary."""
        solver = self.solver
        if solver is not None and hasattr(solver, "set_terminate"):
            solver.set_terminate(self._terminate_callback)

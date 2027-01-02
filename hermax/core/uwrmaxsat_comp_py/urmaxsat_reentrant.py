from __future__ import annotations

import sys
from typing import List


import hermax.core.urmaxsat_comp_py as _urmaxsat
from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.core.utils import run_native_solve


class UWrMaxSATCompReentrant(ReplayFormulaSolverBase):
    """Replay wrapper around UWrMaxSAT competition backend."""

    @classmethod
    def version(cls):
        return "1.4"

    nonunit_soft_policy = "store"

    def _normalize_nonnegative_weight(self, weight: int) -> int:
        w = ReplayFormulaSolverBase._normalize_nonnegative_weight(weight)
        if sys.platform in {"win32", "darwin"} and w >= (1 << 63) - 1:
            raise ValueError("Weight exceeds platform-safe range for UWrMaxSATComp backend.")
        return w

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        solver = _urmaxsat.UWrMaxSAT()
        count = self._load_native(solver, assumptions)
        if not self._soft_unit_by_lit and not self._soft_nonunit:
            # Work around a backend crash on formulas without soft literals.
            solver.addClause([count + 1], 1)
        try:
            status, interrupt = run_native_solve(solver)
            model = solver.getModel(count) if is_feasible(status) else None
        except Exception:
            return ReplaySolveResult(SolveStatus.ERROR, None, None)
        return ReplaySolveResult(status, model, None, interrupt)

    def signature(self) -> str:
        return "urmaxsat-comp-reentrant-ipamir"

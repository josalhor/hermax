from __future__ import annotations

import importlib
import importlib.util
import os
from typing import Dict, List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible

_MAX_I64 = (1 << 63) - 1


def _import_backend():
    if os.environ.get("FORCE_MAXHS_NOT_COMPILED", "").strip() == "1":
        raise ImportError("FORCE_MAXHS_NOT_COMPILED=1")
    return importlib.import_module("hermax.core.maxhs_py")


class MaxHSSolver(ReplayFormulaSolverBase):
    """Re-encoding wrapper around MaxHS with replay-per-solve semantics."""

    @classmethod
    def version(cls):
        return "source:2022"

    nonunit_soft_policy = "store"

    @classmethod
    def is_available(cls) -> bool:
        if os.environ.get("FORCE_MAXHS_NOT_COMPILED", "").strip() == "1":
            return False
        spec = importlib.util.find_spec("hermax.core.maxhs_py")
        return spec is not None

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        if not self.is_available():
            raise RuntimeError(
                "MaxHS native module is not available in this build (likely built without CPLEX)."
            )
        backend = _import_backend()
        self._backend_ctor = backend.MaxHS
        self._terminate_cb = None
        self.solver = None  # compatibility hook for tests monkeypatching backend instance
        super().__init__(formula=formula, *args, **kwargs)

    @staticmethod
    def _normalize_nonnegative_weight(weight: int) -> int:
        if isinstance(weight, bool) or not isinstance(weight, int):
            raise ValueError("Weight must be an integer.")
        if int(weight) < 0:
            raise ValueError("Weight must be a non-negative integer.")
        if int(weight) > _MAX_I64:
            raise OverflowError(f"Weight exceeds int64 max: {weight}")
        return int(weight)

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        if self._terminate_cb is not None and int(self._terminate_cb()) != 0:
            raise RuntimeError("Solver terminated by callback")

        resolved_softs: Dict[int, int] = {}
        for lit, w in self._soft_unit_by_lit.items():
            opp = -int(lit)
            if opp in resolved_softs:
                w_opp = resolved_softs[opp]
                if int(w) > int(w_opp):
                    resolved_softs[int(lit)] = int(w) - int(w_opp)
                    del resolved_softs[opp]
                elif int(w) < int(w_opp):
                    resolved_softs[opp] = int(w_opp) - int(w)
                else:
                    del resolved_softs[opp]
            else:
                resolved_softs[int(lit)] = int(w)

        solver = self.solver
        if solver is None:
            solver = self._backend_ctor()
            self._load_native(solver, assumptions, resolved_softs)
        res = solver.solve()
        code = solver.solve_status() if hasattr(solver, "solve_status") else int(res)
        status = SolveStatus(code) if code in set(SolveStatus) else SolveStatus.UNKNOWN
        return ReplaySolveResult(status, solver.getModel() if is_feasible(status) else None, None)

    def signature(self) -> str:
        return "maxhs-reentrant-ipamir"

    def set_terminate(self, callback) -> None:
        raise NotImplementedError("MaxHS wrapper does not support set_terminate.")

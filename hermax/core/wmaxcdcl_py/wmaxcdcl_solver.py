from __future__ import annotations

import importlib
import importlib.util
from typing import List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus


class WMaxCDCLSolver(ReplayFormulaSolverBase):
    """
    WMaxCDCL fake-incremental wrapper (rebuild-on-solve).

    This wrapper caches the formula and creates
    a fresh WMaxCDCL backend instance on every `solve()` call.
    """

    @classmethod
    def version(cls):
        return "MSE 2024"

    nonunit_soft_policy = "relax"

    @classmethod
    def is_available(cls) -> bool:
        return importlib.util.find_spec("hermax.core.wmaxcdcl") is not None

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        if not self.is_available():
            raise RuntimeError("WMaxCDCL native module is not available in this build.")
        wmaxcdcl_native = importlib.import_module("hermax.core.wmaxcdcl")
        self._backend_ctor = wmaxcdcl_native.WMaxCDCL
        super().__init__(formula=formula, *args, **kwargs)

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        solver = self._backend_ctor()
        count = self._load_native(solver, assumptions)
        if not solver.solve(None):
            return ReplaySolveResult(status=SolveStatus.UNSAT, model=None, cost=None)
        return ReplaySolveResult(SolveStatus.OPTIMUM, solver.getModel(count), None)

    def signature(self) -> str:
        return "WMaxCDCL (plain, rebuild-per-solve)"

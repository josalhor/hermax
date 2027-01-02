from typing import List, Optional

import hermax.core.openwbo as openwbo
from hermax.formula import WCNF

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus


class _OpenWBOSolverBase(ReplayFormulaSolverBase):
    """Replay base for OpenWBO solver variants."""

    @classmethod
    def version(cls):
        return "2.1"

    nonunit_soft_policy = "relax"

    def __init__(self, formula: Optional[WCNF] = None, solver_backend=None, *args, **kwargs):
        if solver_backend is None:
            raise ValueError("solver_backend must be provided.")
        self._backend_ctor = solver_backend
        super().__init__(formula=formula, *args, **kwargs)

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        solver = self._backend_ctor()
        count = self._load_native(solver, assumptions)
        if not solver.solve():
            return ReplaySolveResult(status=SolveStatus.UNSAT, model=None, cost=None)
        return ReplaySolveResult(SolveStatus.OPTIMUM, solver.getModel(count), None)

    def signature(self) -> str:
        return "Open-WBO (base)"


class OLLSolver(_OpenWBOSolverBase):
    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        super().__init__(formula, solver_backend=openwbo.OLL, *args, **kwargs)

    def signature(self) -> str:
        return "Open-WBO (OLL)"


class PartMSU3Solver(_OpenWBOSolverBase):
    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        super().__init__(formula, solver_backend=openwbo.PartMSU3, *args, **kwargs)

    def set_soft(self, lit: int, weight: int) -> None:
        if int(weight) == 0:
            super().set_soft(lit, 0)
            return
        if int(weight) != 1:
            raise ValueError("PartMSU3 only supports soft weight 1.")
        super().set_soft(lit, int(weight))

    def signature(self) -> str:
        return "Open-WBO (PartMSU3)"


class AutoOpenWBOSolver(_OpenWBOSolverBase):
    """Automatic Open-WBO solver that selects OLL, PartMSU3, or MSU3."""

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        super().__init__(formula, solver_backend=openwbo.Auto, *args, **kwargs)

    def signature(self) -> str:
        return "Open-WBO (Auto)"

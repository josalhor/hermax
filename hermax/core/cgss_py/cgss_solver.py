from __future__ import annotations

from typing import List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.internal.pysat_execution import pysat_keyboard_interrupts


def _load_cgss_backend():
    from .vendor.rc2_wce import RC2WCE

    return RC2WCE


class _CGSSBaseSolver(ReplayFormulaSolverBase):
    """Re-encoding wrapper around vendored certified-cgss RC2WCE."""

    @classmethod
    def version(cls):
        return "snapshot:2023-05"

    _pmres_default = False
    _signature = "CGSS (RC2WCE+SS)"
    nonunit_soft_policy = "store"

    @classmethod
    def is_available(cls) -> bool:
        try:
            _ = _load_cgss_backend()
            return True
        except Exception:
            return False

    @staticmethod
    def _normalize_positive_weight(weight: int) -> int:
        if isinstance(weight, bool):
            raise TypeError("Weight must be an int")
        return ReplayFormulaSolverBase._normalize_positive_weight(weight)

    @staticmethod
    def _normalize_nonnegative_weight(weight: int) -> int:
        if isinstance(weight, bool):
            raise TypeError("Weight must be an int")
        return ReplayFormulaSolverBase._normalize_nonnegative_weight(weight)

    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        wcnf = self._journal.to_formula(assumptions)

        try:
            backend_cls = _load_cgss_backend()
            backend = backend_cls(
                wcnf,
                adapt=True,
                exhaust=True,
                minz=True,
                structure_sharing_opts=None,
                no_wce=False,
                pmres=bool(self._pmres_default),
                verbose=0,
            )
            with pysat_keyboard_interrupts():
                model = backend.compute()
            if model is None:
                return ReplaySolveResult(status=SolveStatus.UNSAT, model=None, cost=None)
            return ReplaySolveResult(
                status=SolveStatus.OPTIMUM,
                model=[int(x) for x in model],
                cost=int(backend.cost),
            )
        except SystemExit:
            return ReplaySolveResult(status=SolveStatus.ERROR, model=None, cost=None)
        except Exception:
            return ReplaySolveResult(status=SolveStatus.ERROR, model=None, cost=None)

    def signature(self) -> str:
        return self._signature


class CGSSSolver(_CGSSBaseSolver):
    _pmres_default = False
    _signature = "CGSS (RC2WCE vendored)"


class CGSSPMRESSolver(_CGSSBaseSolver):
    _pmres_default = True
    _signature = "CGSS-PMRES (RC2WCE vendored)"

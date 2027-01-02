from __future__ import annotations

import importlib
import importlib.util
import os
from typing import Callable, List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_native_incremental_base import NativeIncrementalSolverBase
from hermax.core.ipamir_solver_interface import SolveStatus

_MAX_I64 = (1 << 63) - 1


def _import_backend():
    if os.environ.get("FORCE_IMAXHS_NOT_COMPILED", "").strip() == "1":
        raise ImportError("FORCE_IMAXHS_NOT_COMPILED=1")
    return importlib.import_module("hermax.core.imaxhs_py")


class IMaxHSSolver(NativeIncrementalSolverBase):
    @classmethod
    def version(cls):
        return "git:eabe77b36ecdbc849bd0dcb57c022f49d20a0ad8"

    @classmethod
    def is_available(cls) -> bool:
        if os.environ.get("FORCE_IMAXHS_NOT_COMPILED", "").strip() == "1":
            return False
        spec = importlib.util.find_spec("hermax.core.imaxhs_py")
        return spec is not None

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        if not self.is_available():
            raise RuntimeError(
                "IMaxHS native module is not available in this build (likely built without CPLEX)."
            )
        backend = _import_backend()
        self.solver = backend.IMaxHS()
        self._terminate_cb: Optional[Callable[[], int]] = None
        super().__init__(formula=formula, *args, **kwargs)

    def set_soft(self, lit: int, weight: int) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        w = self._normalize_nonnegative_weight(weight)
        if int(w) > _MAX_I64:
            raise OverflowError(f"Weight exceeds int64 max: {weight}")
        self._ensure_var(abs(ilit))
        if w == 0:
            raise NotImplementedError(
                "set_soft(lit, 0) is not supported by this native incremental backend."
            )

        self.solver.addClause([ilit], w)
        self._record_soft(ilit, w)

    def _run_solve(self, assumptions: List[int]):
        if self._terminate_cb is not None and int(self._terminate_cb()) != 0:
            return SolveStatus.INTERRUPTED, None
        return super()._run_solve(assumptions)

    def signature(self) -> str:
        return str(self.solver.signature())

    def set_terminate(self, callback: Optional[Callable[[], int]]) -> None:
        self._terminate_cb = callback
        self.solver.set_terminate(callback)

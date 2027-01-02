from typing import Callable, Optional

import hermax.core.urmaxsat_py as _urmaxsat
from hermax.formula import WCNF

from hermax.core.ipamir_native_incremental_base import NativeIncrementalSolverBase


class UWrMaxSATSolver(NativeIncrementalSolverBase):
    """
    UWrMaxSAT: an efficient MaxSAT solver.
    This solver provides native incremental support through the IPAMIR interface.

    UWrMaxSAT is known for its efficiency in handling various MaxSAT instances,
    combining modern SAT solving techniques with effective MaxSAT algorithms.
    """

    @classmethod
    def version(cls):
        return "2.0.6"

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        self.solver = _urmaxsat.UWrMaxSAT()
        self._signature = str(self.solver.signature())
        super().__init__(formula=formula, *args, **kwargs)

    def set_soft(self, lit: int, weight: int) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        w = self._normalize_nonnegative_weight(weight)
        self._ensure_var(abs(ilit))
        if w == 0:
            raise NotImplementedError(
                "set_soft(lit, 0) is not supported by this native incremental backend."
            )

        self.solver.addClause([ilit], w)
        self._record_soft(ilit, w)

    def signature(self) -> str:
        return self._signature

    def set_terminate(self, callback: Optional[Callable[[], int]]) -> None:
        self._require_open()
        self.solver.set_terminate(callback)

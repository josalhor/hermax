from __future__ import annotations

import importlib
import importlib.util
from typing import List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_native_incremental_base import NativeIncrementalSolverBase
from hermax.core.utils import run_native_solve

_MAX_I32 = (1 << 31) - 1
_MAX_U64 = (1 << 64) - 1


class ApertureSolver(NativeIncrementalSolverBase):
    """Incremental MaxSAT adapter for the native Aperture IPAMIR backend."""

    @classmethod
    def version(cls):
        return "0.1.0dev1"

    @classmethod
    def is_available(cls) -> bool:
        return importlib.util.find_spec("hermax.core._aperture_native") is not None

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        backend = importlib.import_module("hermax.core._aperture_native")
        self.solver = backend.Aperture()
        super().__init__(formula=formula, *args, **kwargs)

    def _normalize_lit(self, lit: int) -> int:
        ilit = super()._normalize_lit(lit)
        if abs(ilit) > _MAX_I32:
            raise OverflowError(f"Literal exceeds Aperture's int32 range: {lit}")
        return ilit

    @staticmethod
    def _normalize_nonnegative_weight(weight: int) -> int:
        value = NativeIncrementalSolverBase._normalize_nonnegative_weight(weight)
        if value > _MAX_U64:
            raise OverflowError(f"Weight exceeds Aperture's uint64 range: {weight}")
        return value

    def _backend_new_var(self, var_id: int) -> None:
        allocated = int(self.solver.new_var())
        if allocated != var_id:
            raise RuntimeError(f"Aperture allocated variable {allocated}, expected {var_id}.")

    def _backend_add_clause(self, clause: List[int]) -> None:
        self.solver.add_clause(clause)

    def set_soft(self, lit: int, weight: int) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        w = self._normalize_nonnegative_weight(weight)
        self._ensure_var(abs(ilit))
        # Aperture's IPAMIR wrapper charges a weighted literal when that
        # literal is true. Hermax set_soft(lit, weight) represents a soft unit
        # clause [lit], so its violation literal has the opposite polarity.
        self.solver.set_soft(-ilit, w)
        self._record_soft(ilit, w)

    def _run_solve(self, assumptions: List[int]):
        for lit in assumptions:
            self.solver.assume(lit)
        return run_native_solve(self.solver)

    def _read_cost(self, model: List[int]) -> int:
        return self.solver.objective_value()

    def signature(self) -> str:
        self._require_open()
        return str(self.solver.signature())

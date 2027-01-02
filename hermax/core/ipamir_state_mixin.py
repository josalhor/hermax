from __future__ import annotations

import math
from typing import List, Optional

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible


class IPAMIRStateMixin:
    _ABNORMAL_STATUSES = {
        SolveStatus.INTERRUPTED,
        SolveStatus.ERROR,
        SolveStatus.UNKNOWN,
    }

    def _init_ipamir_state(self) -> None:
        self._closed: bool = False
        self._status: SolveStatus = SolveStatus.UNKNOWN
        self._model: Optional[List[int]] = None
        self._last_cost: Optional[int | float] = None

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("Solver is closed")

    def _invalidate_solution(self) -> None:
        self._status = SolveStatus.UNKNOWN
        self._model = None
        self._last_cost = None

    def _set_result(
        self,
        *,
        status: SolveStatus,
        model: Optional[List[int]] = None,
        cost: Optional[int | float] = None,
        num_vars: Optional[int] = None,
    ) -> None:
        if not isinstance(status, SolveStatus):
            raise TypeError("status must be a SolveStatus.")
        if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))):
            raise TypeError("cost must be numeric or None.")
        if isinstance(cost, float) and not math.isfinite(cost):
            raise ValueError("cost must be finite or None.")

        if model is not None and not self._is_complete(model, num_vars):
            model = self._normalize_model(model, num_vars)

        self._status = status
        self._model = model
        self._last_cost = cost

    @staticmethod
    def _is_complete(model: List[int], num_vars: Optional[int]) -> bool:
        """Whether ``model`` already lists the variables 1, 2, ... in order."""
        return (
            type(model) is list
            and (num_vars is None or len(model) == num_vars)
            and set(map(type, model)) <= {int}
            and list(map(abs, model)) == list(range(1, len(model) + 1))
        )

    @staticmethod
    def _normalize_model(model: List[int], num_vars: Optional[int]) -> List[int]:
        by_var: dict[int, int] = {}
        for lit in model:
            if isinstance(lit, bool) or not isinstance(lit, int):
                raise TypeError("Model literals must be integers.")
            if lit == 0 or (num_vars is not None and abs(lit) > num_vars):
                raise ValueError("Malformed model contains an invalid literal")
            if abs(lit) in by_var:
                raise ValueError("Malformed model contains duplicate or contradictory literals")
            by_var[abs(lit)] = int(lit)
        if num_vars is None:
            return list(by_var.values())
        return [by_var.get(var, -var) for var in range(1, num_vars + 1)]

    def _maybe_raise_on_abnormal(self, raise_on_abnormal: bool) -> None:
        if raise_on_abnormal and self._status in self._ABNORMAL_STATUSES:
            raise RuntimeError(f"Solver terminated with abnormal status: {self._status.name}")

    def get_status(self) -> SolveStatus:
        return self._status

    def get_cost(self) -> int | float:
        self._require_open()
        if not is_feasible(self._status):
            raise RuntimeError("Cost is only available for feasible status.")
        if self._last_cost is None:
            raise RuntimeError("Objective value unavailable")
        return self._last_cost

    def get_model(self) -> Optional[List[int]]:
        self._require_open()
        if not is_feasible(self._status):
            raise RuntimeError("No model available")
        return list(self._model) if self._model is not None else None

    def val(self, lit: int) -> int:
        self._require_open()
        if not is_feasible(self._status) or self._model is None:
            raise RuntimeError("No model available")

        if isinstance(lit, bool) or not isinstance(lit, int):
            raise TypeError("Literal must be an integer.")
        lit = int(lit)
        if lit == 0:
            raise ValueError("Literal 0 is invalid.")

        num_vars = len(self._model)
        v = abs(lit)
        if v > num_vars:
            raise ValueError("Invalid literal for val().")

        m = self._model[v - 1]
        return 1 if m == (v if lit > 0 else -v) else -1

    def close(self) -> None:
        self._closed = True
        self._invalidate_solution()

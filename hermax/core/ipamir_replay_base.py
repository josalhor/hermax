from __future__ import annotations

import abc
import math
from dataclasses import dataclass
from typing import List, Optional

from hermax.formula import WCNF

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.core.ipamir_state_mixin import IPAMIRStateMixin
from hermax.core.formula_journal import FormulaJournal
from hermax.core.utils import (
    extract_wcnf_data,
    merged_wcnf_soft_units,
    normalize_wcnf_formula,
    soft_cost,
)
from hermax.internal._clause_storage import is_native
from hermax.internal.pysat_execution import pysat_keyboard_interrupts


@dataclass(frozen=True)
class ReplaySolveResult:
    status: SolveStatus
    model: Optional[List[int]]
    cost: Optional[int | float]
    # Raised again once the result is recorded.
    interrupt: Optional[BaseException] = None


class ReplayFormulaSolverBase(IPAMIRStateMixin, IPAMIRSolver, abc.ABC):
    # Non-unit soft policy:
    # - "store": keep as weighted non-unit in _soft_nonunit
    # - "relax": rewrite via add_soft_relaxed with a fresh relax var
    nonunit_soft_policy: str = "store"

    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        formula = normalize_wcnf_formula(formula)
        super().__init__(formula, *args, **kwargs)
        self._init_ipamir_state()

        self._journal = FormulaJournal()

        if formula is not None:
            self._load_initial_formula(formula)

    def new_var(self) -> int:
        self._require_open()
        var = self._journal.new_var()
        self._invalidate_solution()
        return var

    def add_clause(self, clause: List[int], weight: Optional[int | float] = None) -> None:
        self._require_open()
        cl = self._normalize_clause(clause)

        if weight is None:
            self._journal._append_hard(cl)
            self._invalidate_solution()
            return

        self._validate_weight_capability(weight)
        w = self._normalize_positive_weight(weight)
        if len(cl) == 0:
            raise ValueError("Empty soft clause is not allowed.")
        if len(cl) == 1:
            self.set_soft(cl[0], w)
            return

        if self.nonunit_soft_policy == "store":
            self._journal.add_soft_nonunit(cl, w)
            self._invalidate_solution()
            return
        if self.nonunit_soft_policy == "relax":
            b = self.new_var()
            self.add_soft_relaxed(cl, w, relax_var=b)
            return

        raise ValueError(f"Unknown nonunit_soft_policy: {self.nonunit_soft_policy}")

    def add_clauses(self, clauses) -> None:
        if not is_native(clauses):
            super().add_clauses(clauses)
            return
        self._require_open()
        self._journal.add_hards(clauses)
        self._invalidate_solution()

    def set_soft(self, lit: int, weight: int | float) -> None:
        self._require_open()
        ilit = self._normalize_lit(lit)
        self._validate_weight_capability(weight)
        w = self._normalize_nonnegative_weight(weight)
        self._ensure_var(abs(ilit))

        self._journal.set_soft(ilit, w)
        self._invalidate_solution()

    def _validate_weight_capability(self, weight: int | float) -> None:
        if isinstance(weight, float) and not self.supports_float_weights:
            raise TypeError(f"{self.signature()} does not support floating-point weights.")

    def add_soft_unit(self, lit: int, weight: int | float) -> None:
        w = self._normalize_positive_weight(weight)
        self.set_soft(self._normalize_lit(lit), w)

    def _normalize_lit(self, lit: int) -> int:
        if isinstance(lit, bool) or not isinstance(lit, int):
            raise TypeError("Literal must be an integer.")
        ilit = lit
        if ilit == 0:
            raise ValueError("Literal 0 is invalid.")
        return ilit

    def _normalize_clause(self, clause: List[int]) -> List[int]:
        if not isinstance(clause, list):
            raise ValueError("Clause must be a list.")
        return [self._normalize_lit(x) for x in clause]

    @staticmethod
    def _normalize_positive_weight(weight: int) -> int:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise TypeError("Weight must be numeric.")
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if weight <= 0:
            raise ValueError("Weight must be positive.")
        return weight

    @staticmethod
    def _normalize_nonnegative_weight(weight: int | float) -> int | float:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise TypeError("Weight must be numeric.")
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if weight < 0:
            raise ValueError("Weight must be non-negative.")
        return weight

    def _ensure_var(self, var: int) -> None:
        self._journal.ensure_var(var)

    @property
    def num_vars(self) -> int:
        return self._journal.num_vars

    @property
    def _num_vars(self) -> int:
        return self.num_vars

    @property
    def _hard_clauses(self) -> List[List[int]]:
        return self._journal.hard_clauses

    @property
    def _soft_unit_by_lit(self) -> dict[int, int]:
        return self._journal.soft_units

    @property
    def _soft_nonunit(self) -> list[tuple[list[int], int]]:
        return self._journal.soft_nonunit

    def _normalize_assumptions(self, assumptions: Optional[List[int]]) -> List[int]:
        return [self._normalize_lit(a) for a in assumptions] if assumptions else []

    def _compute_wrapper_cost(self, model: List[int]) -> int | float:
        return soft_cost(model, self._soft_unit_by_lit, self._soft_nonunit)

    def _load_native(self, native, assumptions: List[int] = (), softs=None) -> int:
        """Load the formula into a native solver, with assumptions as hard units.

        Returns the variable count. ``softs`` replaces the soft units.
        """
        count = max(self._num_vars, max(map(abs, assumptions), default=0))
        softs = self._soft_unit_by_lit if softs is None else softs
        native.load(count, self._hard_clauses._storage, softs)
        for clause, weight in self._soft_nonunit:
            native.addClause(clause, weight)
        for lit in assumptions:
            native.addClause([lit], None)
        return count

    def solve(
        self,
        assumptions: Optional[List[int]] = None,
        raise_on_abnormal: bool = False,
        time_limit: Optional[float] = None,
    ) -> bool:
        self._require_open()
        self._reject_time_limit(time_limit)
        # Validate before invalidating the previous result, so failed solve
        # calls leave the last successful result queryable.
        self._normalize_assumptions(assumptions)
        self._invalidate_solution()
        return self._solve_replay(assumptions, raise_on_abnormal)

    def _solve_replay(
        self,
        assumptions: Optional[List[int]],
        raise_on_abnormal: bool,
    ) -> bool:
        assumps = self._normalize_assumptions(assumptions)

        try:
            with pysat_keyboard_interrupts():
                result = self._run_replay_solve(assumps)
        except KeyboardInterrupt as exc:
            result = ReplaySolveResult(SolveStatus.INTERRUPTED, None, None, exc)
        if is_feasible(result.status) and result.model is None:
            self._set_result(status=SolveStatus.ERROR, model=None, cost=None)
            return False
        self._set_result(
            status=result.status,
            model=result.model,
            cost=result.cost,
            num_vars=max(self._num_vars, max((abs(lit) for lit in assumps), default=0)),
        )
        if self._model is not None and is_feasible(self._status):
            self._last_cost = self._compute_wrapper_cost(self._model)

        if result.interrupt is not None:
            raise result.interrupt
        self._maybe_raise_on_abnormal(raise_on_abnormal)
        return is_feasible(self._status)

    @abc.abstractmethod
    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        """Replay current cached formula to backend and solve once."""

    def _load_initial_formula(self, formula: WCNF) -> None:
        data = extract_wcnf_data(formula)
        self._journal.ensure_var(data.num_vars)
        self.add_clauses(data.hard)
        for cl, w in merged_wcnf_soft_units(data.soft):
            self.add_clause(list(cl), w)

    def close(self) -> None:
        self._closed = True
        self._journal.clear()
        self._invalidate_solution()

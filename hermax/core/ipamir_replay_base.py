from __future__ import annotations

import abc
import math
from dataclasses import dataclass
from typing import List, Optional
from itertools import chain

from hermax.formula import WCNF

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.core.ipamir_state_mixin import IPAMIRStateMixin
from hermax.core.formula_journal import FormulaJournal
from hermax.core.utils import extract_wcnf_data, normalize_wcnf_formula, merged_wcnf_soft_units


@dataclass(frozen=True)
class ReplaySolveResult:
    status: SolveStatus
    model: Optional[List[int]]
    cost: Optional[int | float]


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
            raise TypeError(
                f"{self.signature()} does not support floating-point weights."
            )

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
        asg = {abs(int(m)): int(m) > 0 for m in model}
        total = 0

        for lit, w in self._soft_unit_by_lit.items():
            v = abs(int(lit))
            val = asg.get(v, False)
            lit_true = val if lit > 0 else (not val)
            if not lit_true:
                total += w

        for cl, w in self._soft_nonunit:
            sat = False
            for l in cl:
                lv = abs(int(l))
                val = asg.get(lv, False)
                if (int(l) > 0 and val) or (int(l) < 0 and not val):
                    sat = True
                    break
            if not sat:
                total += w

        return total

    def _snapshot(self, assumptions_as_hard_units: Optional[List[int]] = None) -> Dict[str, object]:
        return self._journal.snapshot(assumptions_as_hard_units)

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

        result = self._run_replay_solve(assumps)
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

        self._maybe_raise_on_abnormal(raise_on_abnormal)
        return is_feasible(self._status)

    @abc.abstractmethod
    def _run_replay_solve(self, assumptions: List[int]) -> ReplaySolveResult:
        """Replay current cached formula to backend and solve once."""

    def _load_initial_formula(self, formula: WCNF) -> None:
        data = extract_wcnf_data(formula)
        max_var = data.num_vars
        for clause in chain(data.hard, (cl for cl, _ in data.soft)):
            for lit in clause:
                max_var = max(max_var, abs(self._normalize_lit(lit)))
        self._journal.ensure_var(max_var)
        for cl in data.hard:
            self.add_clause(list(cl))
        for cl, w in merged_wcnf_soft_units(data.soft):
            self.add_clause(list(cl), w)

    def close(self) -> None:
        self._closed = True
        self._journal.clear()
        self._invalidate_solution()

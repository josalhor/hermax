from __future__ import annotations

import abc
from typing import Callable, Dict, List, Optional, Tuple

from hermax.formula import WCNF

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.core.ipamir_state_mixin import IPAMIRStateMixin
from hermax.core.interrupt_recovery import InterruptRecovery
from hermax.core.utils import (
    extract_wcnf_data,
    merged_wcnf_soft_units,
    normalize_wcnf_formula,
    run_native_solve,
    soft_cost,
)
from hermax.internal._clause_storage import ClauseStorage, is_native


class NativeIncrementalSolverBase(IPAMIRStateMixin, IPAMIRSolver, InterruptRecovery, abc.ABC):
    def __init__(self, formula: Optional[WCNF] = None, *args, **kwargs):
        formula = normalize_wcnf_formula(formula)
        super().__init__(formula, *args, **kwargs)
        self._init_ipamir_state()
        self._num_vars = 0
        # Includes variables allocated for operations that then failed.
        self._backend_vars = 0
        self._soft_by_lit: Dict[int, int] = {}
        if formula is not None:
            self._load_initial_formula(formula)

    # Called with each new variable, in order, by backends that need to know.
    _backend_new_var: Optional[Callable[[int], None]] = None

    def _ensure_var(self, var: int) -> None:
        if self._backend_new_var is None:
            self._backend_vars = max(self._backend_vars, var)
        while self._backend_vars < var:
            self._backend_new_var(self._backend_vars + 1)
            self._backend_vars += 1

    @property
    def num_vars(self) -> int:
        return self._num_vars

    def _normalize_lit(self, lit: int) -> int:
        if isinstance(lit, bool) or not isinstance(lit, int):
            raise TypeError("Literal must be an integer.")
        ilit = lit
        if ilit == 0:
            raise ValueError("Literal 0 is invalid.")
        return ilit

    def _normalize_assumptions(self, assumptions: Optional[List[int]]) -> List[int]:
        return [self._normalize_lit(x) for x in assumptions] if assumptions else []

    def _normalize_clause(self, clause: List[int]) -> List[int]:
        if not isinstance(clause, list):
            raise ValueError("Clause must be a list.")
        normalized = [self._normalize_lit(x) for x in clause]
        self._ensure_var(max(map(abs, normalized), default=0))
        return normalized

    @staticmethod
    def _normalize_positive_weight(weight: int) -> int:
        if isinstance(weight, bool) or not isinstance(weight, int):
            raise ValueError("Weight must be an integer.")
        if int(weight) <= 0:
            raise ValueError("Weight must be a positive integer.")
        return int(weight)

    @staticmethod
    def _normalize_nonnegative_weight(weight: int) -> int:
        if isinstance(weight, bool) or not isinstance(weight, int):
            raise ValueError("Weight must be an integer.")
        if int(weight) < 0:
            raise ValueError("Weight must be a non-negative integer.")
        return int(weight)

    def set_rebuild_on_interrupt(self, enabled: bool = True) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool.")
        if enabled:
            raise NotImplementedError(
                f"{self.signature()} cannot be interrupted during a live solve."
            )

    def _validate_live_time_limit(self, time_limit: Optional[float]) -> None:
        self._reject_time_limit(time_limit)

    def _backend_add_clause(self, clause: List[int]) -> None:
        self.solver.addClause(clause, None)

    def _backend_add_clauses(self, clauses: ClauseStorage) -> None:
        self.solver.load(0, clauses._storage, {})

    def add_clause(self, clause: List[int]) -> None:
        self._require_open()
        clause = self._normalize_clause(clause)
        self._backend_add_clause(clause)
        self._num_vars = max(self._num_vars, max(map(abs, clause), default=0))
        self._invalidate_solution()

    def add_clauses(self, clauses) -> None:
        if not is_native(clauses):
            super().add_clauses(clauses)
            return
        self._require_open()
        self._ensure_var(clauses.max_var)
        self._backend_add_clauses(clauses)
        self._num_vars = max(self._num_vars, clauses.max_var)
        self._invalidate_solution()

    def _record_soft(self, lit: int, weight: int) -> None:
        """Note a soft unit that the backend has accepted."""
        self._soft_by_lit[lit] = weight
        if not weight:
            del self._soft_by_lit[lit]
        self._num_vars = max(self._num_vars, abs(lit))
        self._invalidate_solution()

    def add_soft_unit(self, lit: int, weight: int) -> None:
        if isinstance(lit, bool) or not isinstance(lit, int) or lit == 0:
            raise ValueError("Soft literal must be a non-zero integer.")
        self.set_soft(lit, self._normalize_positive_weight(weight))

    def _run_solve(self, assumptions: List[int]) -> Tuple[SolveStatus, Optional[BaseException]]:
        if assumptions:
            self.solver.assume(assumptions)
        return run_native_solve(self.solver)

    def _read_cost(self, model: List[int]) -> int:
        return soft_cost(model, self._soft_by_lit)

    def solve(self, assumptions=None, raise_on_abnormal=False, time_limit=None) -> bool:
        self._validate_live_time_limit(time_limit)
        self._require_open()
        self._invalidate_solution()
        assumptions = self._normalize_assumptions(assumptions)
        status, interrupt = self._run_solve(assumptions)
        model = cost = None
        if is_feasible(status):
            model = self.solver.getModel(self.num_vars)
            # Backends may leave assumed variables undefined.
            for lit in assumptions:
                if abs(lit) <= self.num_vars:
                    model[abs(lit) - 1] = lit
            cost = self._read_cost(model)
        self._set_result(status=status, model=model, cost=cost, num_vars=self.num_vars)
        if interrupt is not None:
            raise interrupt
        self._maybe_raise_on_abnormal(raise_on_abnormal)
        return is_feasible(self._status)

    def new_var(self) -> int:
        self._require_open()
        var = self._backend_vars + 1
        self._ensure_var(var)
        self._num_vars = var
        self._invalidate_solution()
        return var

    def close(self) -> None:
        self.solver = None
        self._soft_by_lit.clear()
        super().close()

    def _load_initial_formula(self, formula: WCNF) -> None:
        data = extract_wcnf_data(formula)
        self._ensure_var(data.num_vars)
        self._num_vars = data.num_vars
        self.add_clauses(data.hard)
        for cl, w in merged_wcnf_soft_units(data.soft):
            if not cl:
                raise ValueError("Invalid soft in WCNF.")
            if len(cl) == 1:
                self.add_soft_unit(cl[0], w)
            else:
                self.add_soft_relaxed(list(cl), w, relax_var=self.new_var())

    def get_cost(self) -> int | float:
        self._require_open()
        if not is_feasible(self._status):
            raise RuntimeError("Cost is only available for SAT or OPTIMUM status.")
        if self._last_cost is None:
            raise RuntimeError("Cost is only available for SAT or OPTIMUM status.")
        return self._last_cost

    @abc.abstractmethod
    def signature(self) -> str:  # pragma: no cover - interface method
        raise NotImplementedError

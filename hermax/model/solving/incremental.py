"""Incremental SAT and MaxSAT backend coordination."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Sequence

from pysat.solvers import Solver as PySATSolver

from hermax.core.interrupt_recovery import InterruptRecovery
from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.incremental import CoreTrail as DefaultMaxSATSolver
from hermax.internal.pysat_execution import solve_pysat_with_time_limit
from .result import SolveResult

if TYPE_CHECKING:
    from ..core import Model


class _IncrementalCoordinator:
    """Internal stateful coordinator for Model-native incremental solving."""

    __slots__ = (
        "_model",
        "mode",
        "sat_solver",
        "sat_solver_name",
        "ip_solver",
        "ip_created",
        "solver_factory",
        "solver_kwargs",
        "ip_next_vid",
        "soft_lit_by_id",
        "relaxation_ids",
        "soft_weight_by_lit",
        "hard_routed",
        "soft_routed",
    )

    def __init__(self, model: "Model"):
        self._model = model
        self.mode: str | None = None  # None | sat | maxsat
        self.sat_solver = None
        self.sat_solver_name: str | None = None
        self.ip_solver: IPAMIRSolver | None = None
        self.ip_created = False
        self.solver_factory = None
        self.solver_kwargs: dict = {}
        self.ip_next_vid = 0
        self.soft_lit_by_id: dict[int, int] = {}
        self.relaxation_ids: set[int] = set()
        self.soft_weight_by_lit: dict[int, int | float] = {}
        self.hard_routed = 0
        self.soft_routed = 0

    @property
    def bound(self) -> bool:
        """Whether an incremental backend is currently bound."""
        return self.mode is not None

    def close(self) -> None:
        """Close and clear the currently bound incremental backend."""
        if self.sat_solver is not None:
            self._safe_call(self.sat_solver.delete)
        if self.ip_solver is not None and self.ip_created:
            self._safe_call(self.ip_solver.close)
        self.mode = None
        self.sat_solver = None
        self.sat_solver_name = None
        self.ip_solver = None
        self.ip_created = False
        self.solver_factory = None
        self.solver_kwargs = {}
        self.ip_next_vid = 0
        self.soft_lit_by_id.clear()
        self.relaxation_ids.clear()
        self.soft_weight_by_lit.clear()
        self.hard_routed = 0
        self.soft_routed = 0

    @staticmethod
    def _safe_call(fn) -> None:
        """Backend cleanup; teardown must not mask primary failures."""
        try:
            fn()
        except Exception:
            pass

    def _ip_next_var(self) -> int:
        if self.ip_solver is not None:
            try:
                v = int(self.ip_solver.new_var())
                self.ip_next_vid = max(self.ip_next_vid, v)
                return v
            except NotImplementedError:
                pass
        self.ip_next_vid += 1
        return self.ip_next_vid

    def _reserve_ip_vars(self, max_var: int) -> None:
        """Reserve original DIMACS IDs before allocating auxiliary variables."""
        target = max(0, int(max_var))
        while self.ip_next_vid < target:
            self._ip_next_var()

    def _route_soft_index(self, idx: int, *, weight: int | float | None = None) -> None:
        if self.mode != "maxsat" or self.ip_solver is None:
            return
        m = self._model
        sid = m._soft_store.ids[idx]
        if sid in self.soft_lit_by_id:
            return
        stored_weight, clause = m._soft_store.rows[idx]
        if weight is None:
            weight = stored_weight
        self._reserve_ip_vars(max((abs(int(l)) for l in clause), default=0))
        if weight <= 0:
            return
        lits = list(clause)
        if len(lits) == 1:
            soft_lit = int(lits[0])
            total = self.soft_weight_by_lit.get(soft_lit, 0) + weight
            if soft_lit in self.soft_weight_by_lit:
                self.ip_solver.set_soft(soft_lit, total)
            else:
                self.ip_solver.add_soft_unit(soft_lit, weight)
        else:
            # Even variables absent from the clauses are owned by the
            # model. Reserve them before allocating backend-only IDs.
            self._reserve_ip_vars(m._top_id())
            relax = self._ip_next_var()
            m._reserve_literal_ids_up_to(relax)
            self.relaxation_ids.add(relax)
            self.ip_solver.add_soft_relaxed(lits, weight, relax)
            soft_lit, total = -int(relax), weight
        self.soft_lit_by_id[sid] = soft_lit
        self.soft_weight_by_lit[soft_lit] = total

    def route_deltas(self, hard_start: int, soft_start: int) -> None:
        """Push hard/soft changes since offsets into the bound backend."""
        m = self._model
        if getattr(m, "_semantic", None) is not None and m._semantic.active:
            return
        hard_from = min(hard_start, self.hard_routed)
        soft_from = min(soft_start, self.soft_routed)
        if m._debug_level >= m.DEBUG_DELTA:
            m._debug(
                m.DEBUG_DELTA,
                f"route_deltas mode={self.mode} hard+={max(0, len(m._hard) - hard_from)} soft+={max(0, len(m._soft_store.rows) - soft_from)}",
            )
        if self.mode is None:
            return
        if self.mode == "sat":
            # SAT backend owns hard clauses only.
            if soft_from < len(m._soft_store.rows):
                return
            assert self.sat_solver is not None
            for c in m._hard.iter_from(hard_from):
                self.sat_solver.add_clause(m._clause_to_dimacs_list(c))
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft_store.rows)
            return
        if self.mode == "maxsat":
            assert self.ip_solver is not None
            if hard_from < len(m._hard):
                added = m._hard.tail(hard_from)
                self._reserve_ip_vars(added.max_var)
                self.ip_solver.add_clauses(added)
            for i in range(soft_from, len(m._soft_store.rows)):
                self._route_soft_index(i)
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft_store.rows)

    def bind_sat(self, sat_solver_name: str | None) -> None:
        """Bind an incremental SAT backend on current hard clauses."""
        if self.mode == "sat":
            return
        self.close()
        s = PySATSolver(name=sat_solver_name)
        s.append_formula(self._model.to_cnf().clauses)
        self.mode = "sat"
        self.sat_solver = s
        self.sat_solver_name = sat_solver_name
        self.hard_routed = len(self._model._hard)
        self.soft_routed = len(self._model._soft_store.rows)

    def bind_maxsat(self, solver, solver_kwargs: dict | None) -> None:
        """Bind an incremental MaxSAT backend and replay current formula."""

        if self.mode == "maxsat":
            return
        self.close()
        self.soft_lit_by_id.clear()
        m = self._model
        created = False
        if solver is None:
            solver = DefaultMaxSATSolver
        if isinstance(solver, IPAMIRSolver):
            ip_solver = solver
        else:
            if solver is None or not callable(solver):
                raise ValueError(
                    "incremental MaxSAT requires a solver class/factory or IPAMIRSolver instance."
                )
            # The coordinator is the single owner of formula replay. Passing
            # the WCNF to replayable solver constructors would load it once
            # there and then load it again through the routing loop below.
            ip_solver = solver(formula=None, **(solver_kwargs or {}))
            created = True
            if not isinstance(ip_solver, IPAMIRSolver):
                m._safe_close_backend(ip_solver)
                raise TypeError("solver callable must return an IPAMIRSolver instance.")

        if (
            any(isinstance(w, float) for w, _ in m._soft_store.rows)
            and not ip_solver.supports_float_weights
        ):
            if created:
                m._safe_close_backend(ip_solver)
            raise ValueError(
                "Selected solver does not support native floating-point weights; call set_objective_precision() or choose a compatible solver."
            )

        m._prepare_encoding()
        # Make the backend visible to the allocator while reserving the
        # model's existing variable IDs.  Otherwise reservation would only
        # advance the coordinator counter and not the backend journal.
        self.ip_solver = ip_solver
        self.ip_created = created
        self.ip_next_vid = 0
        try:
            self._reserve_ip_vars(max(int(m._top_id()), m._hard.max_var))
            ip_solver.add_clauses(m._hard)
            self.mode = "maxsat"
            self.solver_factory = solver
            self.solver_kwargs = dict(solver_kwargs or {})
            for i in range(len(m._soft_store.rows)):
                self._route_soft_index(i)
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft_store.rows)
        except Exception:
            self.close()
            raise

    def _solve_live_sat(
        self, assumptions: Sequence[int], time_limit: Optional[float]
    ) -> SolveResult:
        """Solve on the bound PySAT instance without discarding its state."""
        assert self.sat_solver is not None
        try:
            sat = solve_pysat_with_time_limit(
                self.sat_solver,
                assumptions=assumptions,
                time_limit=time_limit,
            )
        except KeyboardInterrupt:
            # PySAT abandons the search midway; the next solve binds afresh.
            self.close()
            raise
        except NotImplementedError as exc:
            raise NotImplementedError(
                f"PySAT backend {self.sat_solver_name!r} does not support live time-limited solving."
            ) from exc
        if sat is None:
            return SolveResult(
                self._model,
                status="interrupted",
                raw_model=None,
                cost=None,
                backend=f"pysat.{self.sat_solver_name}",
            )
        if not sat:
            return SolveResult(
                self._model,
                status="unsat",
                raw_model=None,
                cost=None,
                backend=f"pysat.{self.sat_solver_name}",
            )
        model = self.sat_solver.get_model() or []
        status = "sat"
        cost = None
        if self._model._objective_constant != 0:
            # A constant objective has no soft clauses. SAT already produced
            # an optimal assignment because every satisfying assignment has
            # the same objective value.
            status = "optimum"
            cost = self._model._format_objective_cost(self._model._objective_constant)
        return SolveResult(
            self._model,
            status=status,
            raw_model=model,
            cost=cost,
            backend=f"pysat.{self.sat_solver_name}",
        )

    def update_soft_weight(
        self,
        soft_id: int,
        new_weight: int | float,
        *,
        allow_zero: bool = False,
        allow_when_sat: bool = False,
    ) -> None:
        """Update one soft weight in bound backend state."""
        m = self._model
        sid = int(soft_id)
        if not m._soft_store.contains(sid):
            raise KeyError(f"Unknown soft id {soft_id!r}")
        idx = m._soft_store.index_of(sid)
        old_w, _clause = m._soft_store.rows[idx]
        if self.mode == "sat":
            if allow_when_sat:
                if m._debug_level >= m.DEBUG_DELTA:
                    m._debug(m.DEBUG_DELTA, f"update_soft route skipped in SAT mode sid={sid}")
                return
            raise ValueError("Cannot update soft weights while bound to SAT incremental backend.")
        if self.mode == "maxsat":
            if self.ip_solver is None:
                return
            if new_weight == 0 and not allow_zero:
                raise ValueError("Cannot set soft weight to zero without allow_zero=True.")
            lit = self.soft_lit_by_id.get(sid)
            if lit is None:
                self._route_soft_index(idx, weight=new_weight)
                return
            if m._debug_level >= m.DEBUG_DELTA:
                m._debug(
                    m.DEBUG_DELTA,
                    f"update_soft route maxsat sid={sid} lit={int(lit)} new={int(new_weight)}",
                )
            total = (self.soft_weight_by_lit[lit] - old_w) + new_weight
            self.ip_solver.set_soft(int(lit), total)
            self.soft_weight_by_lit[lit] = total

    def prepare(
        self,
        *,
        sat_solver_name: str | None,
        backend: str,
        solver,
        solver_kwargs: dict | None,
        sat_upgrade: str,
        explicit: bool = False,
        assumptions: Optional[Sequence[object]] = None,
    ) -> None:
        """Bind and synchronize the model without searching."""
        m = self._model
        b = (backend or "auto").lower()
        if b not in {"auto", "sat", "maxsat"}:
            raise ValueError("backend must be one of: auto, sat, maxsat")
        su = (sat_upgrade or "upgrade").lower()
        if su not in {"upgrade", "error"}:
            raise ValueError("sat_upgrade must be one of: upgrade, error")

        if explicit and (solver is not None or solver_kwargs is not None):
            if b == "sat":
                raise ValueError("MaxSAT solver options are incompatible with backend='sat'.")
            b = "maxsat"

        # A deferred numeric objective may produce soft rows only after
        # preprocessing. Select the backend from the completed objective.
        if m._has_pending_objectives():
            m._coerce_assumptions(assumptions)
            m._prepare_encoding(route=False)
        has_soft = bool(m._soft_store.rows)
        target = "maxsat" if has_soft or b == "maxsat" or self.mode == "maxsat" else "sat"
        if b == "sat" and target == "maxsat":
            if explicit:
                raise ValueError("Cannot prepare SAT with soft constraints or a MaxSAT binding.")
            if self.mode is None:
                raise ValueError("Cannot bind SAT backend when model has soft clauses.")
            if self.mode == "maxsat":
                raise ValueError("Cannot change incremental backend from MaxSAT to SAT.")
            # Preserve solve()'s legacy upgrade of a bound SAT model with soft clauses.

        if self.mode == "sat" and target == "maxsat" and su == "error":
            if explicit:
                raise ValueError("SAT-to-MaxSAT upgrade is disabled.")
            if has_soft:
                raise ValueError(
                    "Model is locked to SAT incremental backend; soft constraints are not allowed after SAT bind."
                )
            raise ValueError(
                "Cannot change incremental backend from SAT to MaxSAT without soft constraints."
            )

        if explicit:
            self._check_binding_options(target, sat_solver_name, solver, solver_kwargs)
            m.compile(assumptions=assumptions)

        if target != self.mode:
            if target == "sat":
                self.bind_sat((sat_solver_name or "g4") if explicit else sat_solver_name)
            else:
                self.bind_maxsat(solver, solver_kwargs)
        m._prepare_encoding()
        self.route_deltas(len(m._hard), len(m._soft_store.rows))

        if explicit and self.mode == "maxsat":
            assert self.ip_solver is not None
            self._reserve_ip_vars(m._top_id())
            self.ip_solver.flush()

    def _check_binding_options(self, target, sat_solver_name, solver, solver_kwargs):
        """Explicit preparation must not silently ignore solver options."""
        if sat_solver_name is not None:
            if target == "maxsat":
                raise ValueError("sat_solver_name is incompatible with a MaxSAT binding.")
            if self.mode == "sat" and sat_solver_name != self.sat_solver_name:
                raise ValueError("Close the existing solver with close_incremental() first.")
        if self.mode == "maxsat":
            if (
                solver is not None
                and solver is not self.solver_factory
                and solver is not self.ip_solver
            ):
                raise ValueError("Close the existing solver with close_incremental() first.")
            if solver_kwargs is not None and solver_kwargs != self.solver_kwargs:
                raise ValueError("Close the existing solver with close_incremental() first.")

    def solve(
        self,
        *,
        sat_solver_name: str,
        backend: str,
        solver,
        solver_kwargs: dict | None,
        assumptions: Optional[Sequence[object]],
        raise_on_abnormal: bool,
        sat_upgrade: str,
        time_limit: Optional[float],
    ) -> SolveResult:
        """Solve using current incremental state, binding backend if needed."""

        m = self._model
        assumptions_dimacs = m._coerce_assumptions(assumptions)
        self.prepare(
            sat_solver_name=sat_solver_name,
            backend=backend,
            solver=solver,
            solver_kwargs=solver_kwargs,
            sat_upgrade=sat_upgrade,
        )

        if self.mode == "sat":
            return self._solve_live_sat(assumptions_dimacs, time_limit)

        assert self.mode == "maxsat"
        assert self.ip_solver is not None
        if m._rebuild_on_interrupt:
            if not isinstance(self.ip_solver, InterruptRecovery):
                raise NotImplementedError(
                    "The selected live solver does not support interruption recovery."
                )
            self.ip_solver.set_rebuild_on_interrupt(True)
        # Assumptions can reserve otherwise unused IDs after a live bind.
        self._reserve_ip_vars(max(map(abs, assumptions_dimacs), default=0))
        self.ip_solver.solve(
            assumptions=assumptions_dimacs,
            raise_on_abnormal=bool(raise_on_abnormal),
            time_limit=time_limit,
        )
        st = self.ip_solver.get_status()
        status = _map_ipamir_status_to_model_status(st)
        feasible = is_feasible(st)
        raw_model = None
        cost = None
        if feasible:
            raw_model = self.ip_solver.get_model()
            c = self.ip_solver.get_cost()
            cost = m._format_objective_cost(c + m._objective_constant)
        return SolveResult(
            m,
            status=status,
            raw_model=raw_model,
            cost=cost,
            backend=f"hermax.{self.ip_solver.signature()}",
        )


def _map_ipamir_status_to_model_status(status) -> str:
    """Map Hermax/IPAMIR solver statuses to :class:`SolveResult` status strings."""
    # Local import to avoid importing the MaxSAT wrapper stack during module import.

    if status == SolveStatus.OPTIMUM:
        return "optimum"
    if status == SolveStatus.UNSAT:
        return "unsat"
    if status == SolveStatus.INTERRUPTED_SAT:
        return "interrupted_sat"
    if status == SolveStatus.INTERRUPTED:
        return "interrupted"
    if status == SolveStatus.ERROR:
        return "error"
    if status == SolveStatus.UNKNOWN:
        return "unknown"
    return "unknown"

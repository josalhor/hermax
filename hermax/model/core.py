from __future__ import annotations
from ._definitions import LiteralDefinitions
from ._compiled_constraint import CompiledConstraint
from hermax.encoder._compiled import EncodedConstraint
from ._incremental_counting import IncrementalCount
import math
import sys
import time
import warnings
from numbers import Integral
from contextlib import contextmanager
from functools import reduce
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Optional, Sequence, TypedDict, cast
from hermax.formula import CNF, WCNF
from hermax.utils import batcher_odd_even_unary_add_network
from pysat.solvers import Solver as PySATSolver
from hermax.incremental import CoreTrail as DefaultMaxSATSolver
from hermax.non_incremental import RC2 as HermaxRC2
from hermax.core.time_limits import validate_time_limit
from hermax.core.interrupt_recovery import InterruptRecovery
from hermax.core.ipamir_solver_interface import IPAMIRSolver, is_feasible
from hermax.internal.pysat_execution import solve_pysat_with_time_limit
from hermax.internal.sat_replay import PySATReplaySolver

if TYPE_CHECKING:
    from hermax.encoder import ExactTotalizerPool

from .expressions import *
from .expressions import _detection_error, _nonlinear_error, _ensure_model, _ensure_same_model, _ensure_same_model_pair_fast, _LazyIntExpr, _ReifiableClauseGroup, _PredicateLiteral
from .variables import *
from .variables import _BaseVector, _BaseDict, _BaseMatrixView, _MultiplexerInt, _VectorElementInt, _validate_enum_choices
from .encoders import *
from .encoders import _DeferredPBEntry, _EncoderDispatch, _PendingPB, _NormalizedComparison
from ._integer_sum import compile_binary_sum, sum_tree_exceeds_limit
from .encoders import _canonical_pb_cache_key, _affine_pb_cache_key, _affine_pb_normalization
from hermax.internal.structure_facts import StructureFacts
from hermax.internal.pb_normalize import reduce_positive_bound
from ._integer_affine import semantic_affine_pair
from hermax.encoder.pb import PBItem
from hermax.encoder._packed import _ModelPBCompiler as PBCompiler
from ._int_thresholds import ThresholdOwners
from hermax.internal._clause_storage import (
    ClauseStorage as _ClauseStorage,
    to_cnf as _hard_to_cnf,
    to_wcnf as _hard_to_wcnf,
)
from hermax.internal.operation_cache import OperationCache, _Identity, cached_operation
from ._cumulative import cumulative_constraint
from ._binary_integer import uses_binary_integer
from ._semantic_compare import plan_comparison
from ._objective import (
    ObjectiveTerm,
    apply_soft_weights,
    coerce_preference_weight,
    normalize_objective,
    normalize_prepared_objective,
    prepare_objective,
    prepare_soft_preference,
    validate_numeric_objective,
    validate_soft_constraint,
)
from hermax.internal.kmerge import DEFAULT_KMERGE_CONFIG, KMergeConfig


_TABLE_IMPOSSIBLE = object()
STAR = object()


def _resolve_maxsat_backend(name: str):
    if name.lower() == "rc2":
        return HermaxRC2
    if name.lower() == "coretrail":
        return None  # Use the default solver.
    raise ValueError("Unsupported maxsat backend.")


def _realize_integer_source(source):
    return source._realize() if isinstance(source, _LazyIntExpr) else source


def _trunc_quotient(value: int, positive_divisor: int) -> int:
    magnitude = abs(value) // positive_divisor
    return -magnitude if value < 0 else magnitude


class _ObjectiveProxy:
    __slots__ = ("_model", "_lit_to_sid", "_lit_weights", "_offset", "_generation")

    def __init__(self, model: "Model"):
        self._model = model
        self._lit_to_sid: dict[int, int] = {}
        self._lit_weights: dict[int, int | float] = {}
        self._offset: int | float = 0
        self._generation = 0

    def __getitem__(self, weight):
        raise TypeError(
            "obj[w] is no longer supported because its old Boolean and numeric meanings differed. "
            "Use obj += w * expression or obj.add(expression, weight=w) to minimize a cost. "
            "To preserve an old literal preference, minimize w * ~literal."
        )

    def __setitem__(self, weight, value):
        self[weight]

    def _normalize_expr(self, constraint, *, weight):
        return normalize_objective(self._model, constraint, weight=weight)

    def _plan_lit_weights(self, weights: dict[int, int | float]):
        m = self._model
        updates, additions = {}, []
        for dim, weight in weights.items():
            sid = self._lit_to_sid.get(dim)
            if sid is None or sid not in m._soft_id_to_index:
                if weight:
                    additions.append((dim, weight))
            else:
                updates[sid] = weight
        return updates, additions

    def _apply_lit_weights(self, lit_weights: dict[int, int | float], offset: int | float):
        m = self._model
        updates = {
            sid: 0 for sid in m._soft_ids
            if m._soft[m._soft_id_to_index[sid]][0] > 0
        }
        selected, additions = self._plan_lit_weights(lit_weights)
        updates.update(selected)
        created = apply_soft_weights(m, updates, additions)
        self._lit_to_sid.update(created)
        self._lit_weights = {dim: weight for dim, weight in lit_weights.items() if weight > 0}
        m._objective_constant = self._offset = offset
        self._generation += 1
        return self

    def _change_lit_weights(self, weights, offset, *, old_weights=None, old_offset=0):
        m = self._model
        if old_weights is None:
            old_weights = {}
        targets = {}
        for dim in weights | old_weights:
            old_weight = old_weights.get(dim, 0)
            new_weight = weights.get(dim, 0)
            if old_weight == new_weight:
                continue
            sid = self._lit_to_sid.get(dim)
            index = m._soft_id_to_index.get(sid)
            current = m._soft[index][0] if index is not None else 0
            targets[dim] = (current - old_weight) + new_weight
        updates, additions = self._plan_lit_weights(targets)
        created = apply_soft_weights(m, updates, additions)
        self._lit_to_sid.update(created)
        self._lit_weights.update(targets)
        if old_offset != offset:
            m._objective_constant = self._offset = (self._offset - old_offset) + offset

    def set(self, constraint, *, weight: int | float = 1):
        """Replace the entire objective with a numeric cost expression."""
        self._model._ensure_no_tier_objective_active()
        validate_numeric_objective(self._model, constraint)
        _scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        norm_weight = raw if self._model._objective_precision_decimals is not None else _scaled
        weights, offset = self._normalize_expr(constraint, weight=norm_weight) if norm_weight else ({}, 0)
        return self._apply_lit_weights(weights, offset)

    def add(self, expression, *, weight=1) -> ObjectiveTerm:
        """Add a numeric cost and return its handle for later weight updates."""
        self._model._ensure_no_tier_objective_active()
        validate_numeric_objective(self._model, expression)
        scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        value = raw if self._model._objective_precision_decimals is not None else scaled
        snapshot = prepare_objective(self._model, expression)
        weights, offset = normalize_prepared_objective(self._model, snapshot, weight=value) if value else ({}, 0)
        self._change_lit_weights(weights, offset)
        return ObjectiveTerm(self, snapshot, value, weights, offset)

    def update(self, term, *, weight) -> None:
        """Change the weight of one contribution returned by add()."""
        if isinstance(term, SoftRef):
            self._model._ensure_no_tier_objective_active()
            self._reweight_soft(term, weight)
            return
        if not isinstance(term, ObjectiveTerm):
            raise TypeError("term must be a handle returned by obj.add() or add_soft().")
        if term._objective is not self:
            raise ValueError("The handle belongs to a different objective.")
        term._check_active()
        self._model._ensure_no_tier_objective_active()
        self._reweight_term(term, weight)

    def _reweight_term(self, term, weight):
        m = self._model
        scaled, raw = m._coerce_soft_weight(weight, allow_zero=True)
        value = raw if m._objective_precision_decimals is not None else scaled
        snapshot = prepare_objective(self._model, term._expression)
        weights, offset = normalize_prepared_objective(self._model, snapshot, weight=value) if value else ({}, 0)
        self._change_lit_weights(weights, offset, old_weights=term._weights, old_offset=term._offset)
        term._expression = snapshot
        term._weight, term._weights, term._offset = value, weights, offset

    def add_soft(self, constraint, weight: int):
        """Deprecated: prefer a condition to hold with its original polarity."""
        warnings.warn(
            "add_soft() is deprecated. For a literal preference use obj.add(~literal, weight=w); "
            "for a compound condition, reify it with iff() and minimize the negated indicator.",
            FutureWarning, stacklevel=2,
        )
        return self._add_preference(constraint, weight)

    def _add_preference(self, constraint, weight):
        self._model._ensure_no_tier_objective_active()
        scaled_w, raw_w = prepare_soft_preference(self._model, constraint, weight)
        m = self._model
        if not scaled_w and isinstance(constraint, (Literal, bool)):
            gid = m._next_soft_group_id
            m._next_soft_group_id += 1
            m._soft_group_to_ids[gid] = []
            return SoftRef(gid, [], objective=self, weight=raw_w, constraint=constraint)
        if not scaled_w:
            constraint = m._as_clausegroup(constraint)
        gid, sids = m._add_soft(scaled_w, constraint, dedup=bool(m._soft_dedup_enabled), raw_weight=raw_w)
        # An empty soft group is permanently satisfied, even if its source is mutated.
        return SoftRef(gid, sids, objective=self,
                       weight=raw_w if m._objective_precision_decimals is not None else scaled_w,
                       scaled_weight=scaled_w, constraint=True if not sids else None)

    def update_soft(self, target, new_weight):
        """Deprecated: use obj.update(ref, weight=new_weight)."""
        warnings.warn("update_soft() is deprecated; use obj.update(ref, weight=new_weight).",
                      FutureWarning, stacklevel=2)
        self._model._coerce_soft_weight(new_weight, allow_zero=False)
        self._reweight_soft(target, new_weight)

    def _reweight_soft(self, target, new_weight):
        if not isinstance(target, SoftRef):
            raise TypeError("target must be a SoftRef returned by add_soft().")
        if target._objective is not self:
            raise ValueError("SoftRef belongs to a different objective.")
        target._check_active()
        scaled, raw = coerce_preference_weight(self._model, new_weight)
        m = self._model
        if not target.soft_ids and scaled and not target._weight and target._constraint is not True:
            fresh = self._add_preference(target._constraint, new_weight)
            target.group_id, target.soft_ids = fresh.group_id, fresh.soft_ids
            target._weight, target._scaled_weight = fresh._weight, fresh._scaled_weight
            return
        for sid in target.soft_ids:
            current = m._soft[m._soft_id_to_index[sid]][0]
            m._set_soft_weight_internal(sid, current - target._scaled_weight + scaled,
                                       allow_zero=True, allow_when_sat=target._scaled_weight == 0)
            m._soft_raw_weight_by_id[sid] += raw - target._weight
        target._weight = raw if m._objective_precision_decimals is not None else scaled
        target._scaled_weight = scaled

    def clear(self):
        """Clear all numeric costs and soft preferences."""
        m = self._model
        apply_soft_weights(m, {
            sid: 0 for sid in m._soft_ids
            if m._soft[m._soft_id_to_index[sid]][0] > 0
        })
        self._lit_weights.clear()
        m._objective_constant = self._offset = 0
        self._generation += 1
        return self

    def replace_with(self, constraint):
        """Replace the entire objective with a numeric cost expression."""
        return self.set(constraint)

    def __iadd__(self, constraint):
        """Add a numeric cost expression with weight one."""
        self.add(constraint)
        return self


class _TierEntry(TypedDict):
    lit_weights: dict[int, int | float]
    offset: int | float


class _TierObjectiveProxy:
    __slots__ = ("_model", "_tiers", "_generation")

    def __init__(self, model: "Model"):
        self._model = model
        self._tiers: dict[int, _TierEntry] = {}
        self._generation = 0

    def _normalize_expr(self, constraint, *, weight):
        return normalize_objective(self._model, constraint, weight=weight)

    def _ensure_tier(self, tier: int) -> _TierEntry:
        if isinstance(tier, bool) or not isinstance(tier, int):
            raise TypeError("tier index must be an integer.")
        if tier < 0:
            raise ValueError("tier index must be a non-negative integer.")
        return self._tiers.setdefault(int(tier), {"lit_weights": {}, "offset": 0})

    def _check_exclusive(self) -> None:
        self._model._ensure_no_flat_objective_active()

    def add(self, expression, *, weight=1, tier=0) -> ObjectiveTerm:
        """Add a numeric cost to one tier and return its weight handle."""
        self._check_exclusive()
        if isinstance(tier, bool) or not isinstance(tier, int):
            raise TypeError("tier index must be an integer.")
        if tier < 0:
            raise ValueError("tier index must be a non-negative integer.")
        validate_numeric_objective(self._model, expression)
        scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        value = raw if self._model._objective_precision_decimals is not None else scaled
        if self._model._objective_precision_decimals is None and isinstance(value, float) and not value.is_integer():
            raise ValueError("Fractional tier weights require objective precision.")
        snapshot = prepare_objective(self._model, expression)
        weights, offset = normalize_prepared_objective(self._model, snapshot, weight=value) if value else ({}, 0)
        if not value:
            return ObjectiveTerm(self, snapshot, value, weights, offset, tier=tier)
        entry = self._ensure_tier(tier)
        for dim, amount in weights.items():
            entry["lit_weights"][dim] = entry["lit_weights"].get(dim, 0) + amount
        entry["offset"] += offset
        return ObjectiveTerm(self, snapshot, value, weights, offset, tier=tier)

    def update(self, term, *, weight) -> None:
        """Change the weight of one contribution returned by add()."""
        if not isinstance(term, ObjectiveTerm):
            raise TypeError("term must be a handle returned by tier_obj.add().")
        if term._objective is not self:
            raise ValueError("The handle belongs to a different objective.")
        term._check_active()
        self._check_exclusive()
        self._reweight_term(term, weight)

    def _reweight_term(self, term, weight):
        if self._model._objective_precision_decimals is None and isinstance(weight, float) and not weight.is_integer():
            raise ValueError("Fractional updates require objective precision; call set_objective_precision().")
        scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        value = raw if self._model._objective_precision_decimals is not None else scaled
        snapshot = prepare_objective(self._model, term._expression)
        weights, offset = normalize_prepared_objective(self._model, snapshot, weight=value) if value else ({}, 0)
        entry = self._ensure_tier(term._tier)
        for dim in term._weights.keys() | weights.keys():
            entry["lit_weights"][dim] = (entry["lit_weights"].get(dim, 0)
                                        + weights.get(dim, 0) - term._weights.get(dim, 0))
        entry["offset"] += offset - term._offset
        term._expression = snapshot
        term._weight, term._weights, term._offset = value, weights, offset

    def add_soft(self, constraint, weight=1, *, tier=0):
        """Deprecated: reify the condition and add its negated indicator as a cost."""
        warnings.warn("add_soft() is deprecated; use tier_obj.add(~indicator, weight=w, tier=t).",
                      FutureWarning, stacklevel=2)
        self._check_exclusive()
        # Validate all arguments before compiling the condition.
        prepare_soft_preference(self._model, constraint, weight)
        if isinstance(tier, bool) or not isinstance(tier, int):
            raise TypeError("tier index must be an integer.")
        if tier < 0:
            raise ValueError("tier index must be a non-negative integer.")
        if isinstance(constraint, Literal):
            return self.add(~constraint, weight=weight, tier=tier)
        if isinstance(constraint, bool):
            return self.add(int(not constraint), weight=weight, tier=tier)
        group = self._model._as_clausegroup(constraint)
        if group.is_empty():
            return self.add(0, weight=weight, tier=tier)
        self._model._ensure_deferred_defs_in_group(group)
        clause = group.single_clause_or_none()
        if clause is not None and not clause:
            return self.add(1, weight=weight, tier=tier)
        if clause is not None and len(clause) == 1:
            penalty = ~self._model._dimacs_to_lit(clause[0])
        else:
            penalty = self._model.bool()
            self._model &= group.only_if(~penalty)
        return self.add(penalty, weight=weight, tier=tier)

    def __getitem__(self, key):
        raise TypeError("Weighted tier_obj indexing is no longer supported. "
                        "Use tier_obj.add(expression, weight=w, tier=t) or set_lexicographic().")

    def __setitem__(self, key, value):
        self[key]

    def set_lexicographic(self, *expressions):
        """Replace all tiers with numeric costs, highest priority first."""
        self._check_exclusive()
        normalized = [self._normalize_expr(expr, weight=1) for expr in expressions]
        self.clear()
        for tier, (weights, offset) in enumerate(normalized):
            self._tiers[tier] = {"lit_weights": weights, "offset": offset}
        return self

    def clear(self):
        self._tiers.clear()
        self._generation += 1
        return self

    def is_active(self) -> bool:
        for _tier, d in self._tiers.items():
            lw = d.get("lit_weights", {})
            off = d.get("offset", 0)
            if isinstance(lw, dict) and any(v > 0 for v in lw.values()):
                return True
            if off != 0:
                return True
        return False

    def iter_active_tiers(self) -> list[tuple[int, dict[int, int | float], int | float]]:
        out: list[tuple[int, dict[int, int | float], int | float]] = []
        for tier in sorted(self._tiers.keys()):
            d = self._tiers[tier]
            lw_raw = d.get("lit_weights", {})
            off = d.get("offset", 0)
            if not isinstance(lw_raw, dict):
                continue
            lw = {int(k): v for k, v in lw_raw.items() if v > 0}
            out.append((int(tier), lw, off))
        return out

    def _scaled_cost(self, lit_weights, offset, assignment):
        return offset + sum(
            weight for dim, weight in lit_weights.items()
            if not assignment[self._model._dimacs_to_lit(dim)]
        )


class SolveResult:
    """Convenience result object returned by :meth:`Model.solve`."""
    __slots__ = ("status", "raw_model", "cost", "assignment", "backend", "tier_costs", "tier_models")

    def __init__(
        self,
        model: "Model",
        *,
        status: str,
        raw_model: Sequence[int] | None,
        cost: int | float | None,
        backend: str,
        tier_costs: Optional[list[int | float]] = None,
        tier_models: Optional[list[list[int]]] = None,
    ):
        self.status = status
        self.raw_model = list(raw_model) if raw_model is not None else None
        self.cost = cost
        self.backend = backend
        self.assignment = AssignmentView(model, self.raw_model or [])
        self.tier_costs = list(tier_costs) if tier_costs is not None else None
        self.tier_models = [list(m) for m in tier_models] if tier_models is not None else None

    @property
    def ok(self) -> bool:
        """Return ``True`` when a feasible assignment is available."""
        return self.status in {"sat", "optimum", "interrupted_sat"}

    @property
    def proven(self) -> bool:
        """Return ``True`` when satisfiability, unsatisfiability or optimality is established."""
        return self.status in {"sat", "optimum", "unsat"}

    def __getitem__(self, obj):
        return self.assignment[obj]


class SoftRef:
    """Reference handle returned by :meth:`Model.obj.add_soft`."""

    __slots__ = ("group_id", "soft_ids", "_objective", "_generation", "_weight", "_constraint", "_precision", "_scaled_weight")

    def __init__(self, group_id: int, soft_ids: Sequence[int], *, objective=None, weight=0, scaled_weight=0, constraint=None):
        self.group_id = int(group_id)
        self.soft_ids = tuple(int(s) for s in soft_ids)
        self._objective = objective
        self._generation = objective._generation if objective is not None else None
        self._weight = weight
        self._constraint = constraint
        self._scaled_weight = scaled_weight
        self._precision = objective._model._objective_precision_decimals if objective is not None else None

    def _check_active(self):
        if self._objective is None or self._generation != self._objective._generation:
            raise ValueError("This soft preference was cleared or replaced, or has no active objective.")
        if self._precision != self._objective._model._objective_precision_decimals:
            raise ValueError("Objective precision changed; recreate this legacy preference handle.")

    @property
    def weight(self):
        self._check_active()
        return self._weight


    def __iter__(self):
        return iter(self.soft_ids)

    def __len__(self) -> int:
        return len(self.soft_ids)

    def __repr__(self) -> str:
        return f"SoftRef(group_id={self.group_id}, soft_ids={list(self.soft_ids)})"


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
        sid = m._soft_ids[idx]
        if sid in self.soft_lit_by_id:
            return
        stored_weight, clause = m._soft[idx]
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
        hard_from = min(hard_start, self.hard_routed)
        soft_from = min(soft_start, self.soft_routed)
        if m._debug_level >= m.DEBUG_DELTA:
            m._debug(
                m.DEBUG_DELTA,
                f"route_deltas mode={self.mode} hard+={max(0, len(m._hard)-hard_from)} soft+={max(0, len(m._soft)-soft_from)}",
            )
        if self.mode is None:
            return
        if self.mode == "sat":
            # SAT backend owns hard clauses only.
            if soft_from < len(m._soft):
                return
            assert self.sat_solver is not None
            for c in m._hard.iter_from(hard_from):
                self.sat_solver.add_clause(m._clause_to_dimacs_list(c))
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft)
            return
        if self.mode == "maxsat":
            assert self.ip_solver is not None
            for c in m._hard.iter_from(hard_from):
                clause = m._clause_to_dimacs_list(c)
                self._reserve_ip_vars(max((abs(int(l)) for l in clause), default=0))
                self.ip_solver.add_clause(clause)
            for i in range(soft_from, len(m._soft)):
                self._route_soft_index(i)
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft)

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
        self.soft_routed = len(self._model._soft)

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
                raise ValueError("incremental MaxSAT requires a solver class/factory or IPAMIRSolver instance.")
            # The coordinator is the single owner of formula replay. Passing
            # the WCNF to replayable solver constructors would load it once
            # there and then load it again through the routing loop below.
            ip_solver = solver(formula=None, **(solver_kwargs or {}))
            created = True
            if not isinstance(ip_solver, IPAMIRSolver):
                if hasattr(ip_solver, "close"):
                    self._safe_call(ip_solver.close)
                raise TypeError("solver callable must return an IPAMIRSolver instance.")

        if any(isinstance(w, float) for w, _ in m._soft) and not bool(getattr(ip_solver, "supports_float_weights", False)):
            if created:
                m._safe_close_backend(ip_solver)
            raise ValueError("Selected solver does not support native floating-point weights; call set_objective_precision() or choose a compatible solver.")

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
            for i in range(len(m._soft)):
                self._route_soft_index(i)
            self.hard_routed = len(m._hard)
            self.soft_routed = len(m._soft)
        except Exception:
            self.close()
            raise

    def _solve_live_sat(self, assumptions: Sequence[int], time_limit: Optional[float]) -> SolveResult:
        """Solve on the bound PySAT instance without discarding its state."""
        assert self.sat_solver is not None
        try:
            sat = solve_pysat_with_time_limit(
                self.sat_solver,
                assumptions=assumptions,
                time_limit=time_limit,
            )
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
        if sid not in m._soft_id_to_index:
            raise KeyError(f"Unknown soft id {soft_id!r}")
        idx = m._soft_id_to_index[sid]
        old_w, _clause = m._soft[idx]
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
        self, *, sat_solver_name: str | None, backend: str, solver,
        solver_kwargs: dict | None, sat_upgrade: str,
        explicit: bool = False, assumptions: Optional[Sequence[object]] = None,
    ) -> None:
        """Bind and synchronize the model without searching."""
        m = self._model
        has_soft = bool(m._soft)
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
                raise ValueError("Model is locked to SAT incremental backend; soft constraints are not allowed after SAT bind.")
            raise ValueError("Cannot change incremental backend from SAT to MaxSAT without soft constraints.")

        if explicit:
            self._check_binding_options(target, sat_solver_name, solver, solver_kwargs)
            m.compile(assumptions=assumptions)

        if target != self.mode:
            if target == "sat":
                self.bind_sat((sat_solver_name or "g4") if explicit else sat_solver_name)
            else:
                self.bind_maxsat(solver, solver_kwargs)
        m._prepare_encoding()
        self.route_deltas(len(m._hard), len(m._soft))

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
            if solver is not None and solver is not self.solver_factory and solver is not self.ip_solver:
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
        from hermax.core.ipamir_solver_interface import is_feasible

        m = self._model
        assumptions_dimacs = m._coerce_assumptions(assumptions)
        self.prepare(sat_solver_name=sat_solver_name, backend=backend,
                     solver=solver, solver_kwargs=solver_kwargs, sat_upgrade=sat_upgrade)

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
        return SolveResult(m, status=status, raw_model=raw_model, cost=cost, backend=f"hermax.{self.ip_solver.signature()}")


def _map_ipamir_status_to_model_status(status) -> str:
    """Map Hermax/IPAMIR solver statuses to :class:`SolveResult` status strings."""
    # Local import to avoid importing the MaxSAT wrapper stack during module import.
    from hermax.core.ipamir_solver_interface import SolveStatus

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


class Model:
    """Pure-Python SAT/MaxSAT modeling container.

    ``Model`` stores hard constraints and weighted soft constraints. Other
    modeling objects stay immutable when operators create new values.
    """
    __slots__ = (
        "_next_id",
        "_registry",
        "_lits_by_id",
        "_intvar_threshold_owner_by_litid",
        "_intvar_eq_owner_by_litid",
        "_container_names",
        "_definitions",
        "_count_encoder",
        "_anon_counter",
        "_hard",
        "_soft",
        "_objective_constant",
        "_const_lits",
        "_soft_ids",
        "_soft_id_to_index",
        "_next_soft_id",
        "_soft_group_to_ids",
        "_soft_id_to_group",
        "_next_soft_group_id",
        "_soft_raw_weight_by_id",
        "_inc_state",
        "_rebuild_on_interrupt",
        "_obj_proxy",
        "_tier_obj_proxy",
        "_pb_clause_cache",
        "_operation_cache",
        "_structure_facts",
        "_pending_pb_constraints",
        "_auto_commit_pb",
        "_merge_pb_optimization_enabled",
        "_kmerge_config",
        "_allow_negative_objective_offsets",
        "_soft_dedup_enabled",
        "_soft_gcd_opt_enabled",
        "_objective_precision_decimals",
        "_objective_precision_scale",
        "_debug_level",
        "_debug_stream",
        "_encoding_profile",
        "_binary_min_domain",
        "_binary_int_bits",
    )

    # Global default policy (instance copies this value at construction).
    ALLOW_NEGATIVE_OBJECTIVE_OFFSETS = True
    SOFT_DEDUP_ENABLED = True
    SOFT_GCD_OPTIMIZATION_ENABLED = True
    MERGE_PB_OPTIMIZATION_ENABLED = False
    DEBUG_NONE = 0
    DEBUG_DELTA = 1
    DEBUG_COMPILE = 2
    DEBUG_VERBOSE = 3

    def __init__(self) -> None:
        self._binary_min_domain: int | None = 64
        self._binary_int_bits: set[int] = set()
        self._next_id = 1
        self._registry: dict[str, Literal] = {}
        self._lits_by_id: dict[int, Literal] = {}
        self._intvar_threshold_owner_by_litid = ThresholdOwners()
        self._intvar_eq_owner_by_litid: dict[int, tuple["IntVar", int]] = {}
        self._container_names: set[str] = set()
        self._definitions = LiteralDefinitions()
        self._count_encoder: ExactTotalizerPool | None = None
        self._anon_counter = 0
        self._hard = _ClauseStorage()
        self._soft: list[tuple[int | float, tuple[int, ...]]] = []
        self._objective_constant: int | float = 0
        self._const_lits: dict[bool, Literal] = {}
        self._soft_ids: list[int] = []
        self._soft_id_to_index: dict[int, int] = {}
        self._next_soft_id = 1
        self._soft_group_to_ids: dict[int, list[int]] = {}
        self._soft_id_to_group: dict[int, int] = {}
        self._next_soft_group_id = 1
        self._soft_raw_weight_by_id: dict[int, int | float] = {}
        self._inc_state = _IncrementalCoordinator(self)
        self._rebuild_on_interrupt = False
        self._obj_proxy = _ObjectiveProxy(self)
        self._tier_obj_proxy = _TierObjectiveProxy(self)
        self._pb_clause_cache: dict[tuple, CompiledConstraint] = {}
        self._operation_cache = OperationCache()
        self._structure_facts = StructureFacts()
        self._pending_pb_constraints: list[_DeferredPBEntry] = []
        self._auto_commit_pb = False
        self._merge_pb_optimization_enabled = bool(self.MERGE_PB_OPTIMIZATION_ENABLED)
        self._kmerge_config = DEFAULT_KMERGE_CONFIG
        self._allow_negative_objective_offsets = bool(self.ALLOW_NEGATIVE_OBJECTIVE_OFFSETS)
        self._soft_dedup_enabled = bool(self.SOFT_DEDUP_ENABLED)
        self._soft_gcd_opt_enabled = bool(self.SOFT_GCD_OPTIMIZATION_ENABLED)
        self._objective_precision_decimals: int | None = None
        self._objective_precision_scale: int = 1
        self._debug_level = 0
        self._debug_stream = None
        self._encoding_profile: EncodingProfile | None = None

    def set_debug(self, level: int = 1, stream=None) -> None:
        """Configure model debug tracing.

        Levels:
            * 0: disabled
            * 1: delta-level logs (hard/soft additions, weight updates)
            * 2: compiler summaries (normalized PB/Card form, cache hit/miss)
            * 3: verbose clause dumps
        """
        if not isinstance(level, int) or int(level) < 0:
            raise ValueError("debug level must be a non-negative integer.")
        self._debug_level = int(level)
        self._debug_stream = stream

    def set_integer_binary_threshold(self, min_domain: int | None = 64) -> None:
        """Use binary for new integer domains of at least this many values.

        ``None`` selects order encoding for new integers. Existing integers
        and views retain their representation. The setting also applies to
        integers created by vectors, matrices, and derived operations.
        """
        if min_domain is not None and (
            isinstance(min_domain, bool) or not isinstance(min_domain, int) or min_domain < 2
        ):
            raise ValueError("min_domain must be an integer >= 2 or None.")
        self._binary_min_domain = min_domain

    def set_merge_pb_optimization(self, enabled: bool = True) -> None:
        """Enable or disable deferred PB batch merge optimization."""
        self._merge_pb_optimization_enabled = bool(enabled)

    def set_rebuild_on_interrupt(self, enabled: bool = True) -> None:
        """Allow a live incremental backend to rebuild after interruption.

        The setting is forwarded when a MaxSAT backend is bound. It is only
        meaningful for native incremental solvers that explicitly support it.
        """
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool.")
        self._rebuild_on_interrupt = enabled
        if self._inc_state.ip_solver is not None:
            if not isinstance(self._inc_state.ip_solver, InterruptRecovery):
                raise NotImplementedError(
                    "The selected live solver does not support interruption recovery."
                )
            self._inc_state.ip_solver.set_rebuild_on_interrupt(enabled)

    def set_kmerge_config(self, config: KMergeConfig | None = None, **kwargs) -> None:
        """Replace or update the K-MERGE heuristic configuration."""
        cfg = config or self._kmerge_config
        if kwargs:
            cfg = cfg.with_updates(**kwargs)
        self._kmerge_config = cfg

    def _debug(self, level: int, message: str) -> None:
        if int(self._debug_level) < int(level):
            return
        out = self._debug_stream if self._debug_stream is not None else sys.stderr
        out.write(f"[hermax:model:L{int(level)}] {message}\n")
        try:
            out.flush()
        except (OSError, ValueError):
            pass

    def _clause_to_dimacs_list(self, clause: "Clause | Sequence[int]") -> list[int]:
        if isinstance(clause, Clause):
            return list(clause.dimacs)
        return list(clause)

    @staticmethod
    def _safe_close_backend(obj) -> None:
        """Close for backend objects used during solve/bootstrap."""
        close = getattr(obj, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            pass

    def enable_profiling(self, enabled: bool = True) -> None:
        """Enable or disable structured encoding profiling."""
        self._encoding_profile = EncodingProfile() if enabled else None

    def get_encoding_profile(self) -> EncodingProfile | None:
        """Return the current encoding profile object, if enabled."""
        return self._encoding_profile

    @contextmanager
    def profile_scope(
        self,
        kind: str,
        *,
        label: str | None = None,
        metadata: Mapping[str, object] | None = None,
    ):
        """Profile a block of encoding work as a nested event."""
        profile = self._encoding_profile
        if profile is None:
            yield None
            return
        event = profile.begin(self, kind=kind, label=label, metadata=metadata)
        try:
            yield event
        except Exception:
            profile.end(self, event, success=False)
            raise
        profile.end(self, event, success=True)

    def set_objective_offset_policy(self, *, allow_negative: bool) -> None:
        """Set objective constant-offset policy for this model instance.

        Args:
            allow_negative: If ``False``, objective operations that require a
                negative internal constant offset raise ``ValueError``.

        Notes:
            This policy is used by both flat objectives (``model.obj``) and
            tiered objectives (``model.tier_obj``).
        """
        self._allow_negative_objective_offsets = bool(allow_negative)

    def set_soft_dedup(self, enabled: bool) -> None:
        """Enable or disable duplicate soft-clause accumulation on ``add_soft``."""
        self._soft_dedup_enabled = bool(enabled)

    def set_soft_gcd_optimization(self, enabled: bool) -> None:
        """Enable or disable one-shot MaxSAT soft-weight GCD scaling."""
        self._soft_gcd_opt_enabled = bool(enabled)

    def set_auto_pb_commit(self, enabled: bool) -> None:
        """Enable or disable immediate materialization of deferred PB/Card clauses.

        By default, pure Boolean PB/Card fallback encodings are deferred until
        export or solve. Enabling this toggle compiles those clauses as soon as
        they are added.
        """
        self._auto_commit_pb = bool(enabled)

    def set_objective_precision(self, *, decimals: int) -> None:
        """Enable/adjust decimal precision for objective-side soft weights.

        Notes:
            Precision applies to objective entry points (``model.obj``,
            ``model.tier_obj``, and ``add_soft`` weight parsing).
            Numeric objective coefficients are scaled and rounded before
            threshold compression and conversion to soft clauses.
            PB/Card arithmetic constraints still require integer coefficients
            and constants.
        """
        if isinstance(decimals, bool) or not isinstance(decimals, int) or int(decimals) < 0:
            raise ValueError("decimals must be a non-negative integer.")
        if decimals == self._objective_precision_decimals:
            return
        if self._obj_proxy._lit_weights or self._obj_proxy._offset or self._tier_obj_proxy._tiers:
            raise ValueError(
                "Configure objective precision before adding numeric costs; "
                "clear the objective before changing precision."
            )
        scale = 10 ** int(decimals)
        updates = []
        for sid in self._soft_ids:
            if self._soft[self._soft_id_to_index[sid]][0] <= 0:
                continue
            raw = self._soft_raw_weight_by_id.get(sid, 0.0)
            if raw <= 0:
                continue
            scaled = int(round(raw * scale))
            if scaled <= 0:
                raise ValueError("Configured precision rounds an existing positive soft weight to zero.")
            updates.append((sid, scaled))
        apply_soft_weights(self, dict(updates))
        self._objective_precision_decimals = int(decimals)
        self._objective_precision_scale = scale

    def _coerce_soft_weight(self, weight, *, allow_zero: bool = False) -> tuple[int | float, int | float]:
        if isinstance(weight, bool):
            raise ValueError("Objective weight must be a number, not bool.")
        if self._objective_precision_decimals is None:
            if isinstance(weight, int):
                w: int | float = int(weight)
            else:
                if not isinstance(weight, float):
                    raise ValueError("weight must be an int or float")
                if not math.isfinite(weight):
                    raise ValueError("Objective weight must be finite.")
                w = weight
            if allow_zero:
                if w < 0:
                    raise ValueError("Soft weight must be non-negative.")
            else:
                if w <= 0:
                    raise ValueError("weight must be positive")
            return w, w

        if not isinstance(weight, (int, float)):
            raise ValueError("Soft weight must be int/float when objective precision is enabled.")
        raw = weight
        if isinstance(raw, float) and not math.isfinite(raw):
            raise ValueError("Objective weight must be finite.")
        if allow_zero:
            if raw < 0:
                raise ValueError("Soft weight must be non-negative.")
        else:
            if raw <= 0:
                raise ValueError("Soft weight must be positive.")
        scaled = int(round(raw * self._objective_precision_scale))
        if allow_zero:
            if scaled < 0:
                raise ValueError("Soft weight rounds below zero for current precision.")
        else:
            if scaled <= 0:
                raise ValueError("Soft weight rounds to zero for current precision.")
        return scaled, raw

    def _format_objective_cost(self, scaled_cost: int | float) -> int | float:
        if self._objective_precision_decimals is None:
            return scaled_cost if isinstance(scaled_cost, float) else int(scaled_cost)
        if self._objective_precision_decimals == 0:
            return int(scaled_cost)
        return round(float(scaled_cost) / float(self._objective_precision_scale), self._objective_precision_decimals)

    @staticmethod
    def _is_integral_number(x) -> bool:
        if isinstance(x, bool):
            return False
        if isinstance(x, int):
            return True
        if isinstance(x, float):
            return x.is_integer()
        return False

    def _validate_integral_pbexpr(self, expr: PBExpr) -> None:
        for t in expr.terms:
            if not self._is_integral_number(t.coefficient):
                raise ValueError("PB/Card constraints require integer coefficients. Use objective precision for fractional objective weights.")
        if not self._is_integral_number(expr.constant):
            raise ValueError("PB/Card constraints require integer constants. Use objective precision for fractional objective weights.")
        for c, _v in expr.int_terms:
            if not self._is_integral_number(c):
                raise ValueError("PB/Card constraints require integer coefficients. Use objective precision for fractional objective weights.")

    def _lower_hard_pb(self, expression: PBExpr) -> PBExpr:
        """Lower an arithmetic expression exactly for hard-constraint compilation.

        Objective quantization is deliberately not part of this boundary.
        All encoder entry points must receive integer Boolean terms, never
        silently discard the semantic integer operands.
        """
        _ensure_model(self, expression)
        lowered = expression._realize_int_terms(self)
        self._validate_integral_pbexpr(lowered)
        return lowered

    @property
    def obj(self) -> _ObjectiveProxy:
        """Objective proxy for additive and replacement objective operations.

        Notes:
            ``model.obj`` and ``model.tier_obj`` are mutually exclusive.
            Clear one objective mode before activating the other.
        """
        return self._obj_proxy

    @obj.setter
    def obj(self, new_expr):
        """Replace the current objective using expression syntax."""
        # Augmented assignment on attributes may rebind back the same proxy.
        if new_expr is self._obj_proxy:
            return
        self._obj_proxy.replace_with(new_expr)

    @property
    def tier_obj(self) -> _TierObjectiveProxy:
        """Lexicographic objective proxy (tiered optimization).

        Notes:
            ``model.tier_obj`` cannot be used together with flat objective
            operations (``model.obj``/``add_soft``).
        """
        return self._tier_obj_proxy

    def _has_active_flat_objective(self) -> bool:
        return bool(self._objective_constant) or any(w > 0 for w, _ in self._soft)

    def _ensure_no_flat_objective_active(self) -> None:
        if self._has_active_flat_objective():
            raise ValueError("model.obj/add_soft and model.tier_obj are mutually exclusive. Clear model.obj first.")

    def _ensure_no_tier_objective_active(self) -> None:
        if self._tier_obj_proxy.is_active():
            raise ValueError("model.obj/add_soft and model.tier_obj are mutually exclusive. Clear model.tier_obj first.")

    def _reserve_name(self, name: Optional[str]) -> str:
        if name is None:
            while True:
                self._anon_counter += 1
                candidate = f"_v{self._anon_counter}"
                if candidate not in self._registry and candidate not in self._container_names:
                    return candidate
        if not isinstance(name, str):
            raise TypeError("name must be a string or None.")
        if name.startswith("__"):
            raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
        if name in self._registry or name in self._container_names:
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        return name

    def fresh_internal_bool(self, debug_name: Optional[str] = None) -> Literal:
        """Return a fresh internal helper literal.

        Internal helpers are intentionally not added to the public model
        registry. ``debug_name`` is advisory only and does not affect identity.
        """
        del debug_name
        name = self._reserve_name(None)
        return self._new_literal_pair(name)

    def canonical_internal_bool(
        self, key: object, debug_name: Optional[str] = None, *,
        definition: Callable[[Literal], ClauseGroup] | None = None,
    ) -> Literal:
        """Return a canonical reusable internal helper literal for ``key``.

        Repeated requests with the same semantic ``key`` return the same
        internal literal. The helper remains hidden from the public registry.
        ``definition`` is evaluated only when creating a new helper.
        """
        del debug_name
        return self._definitions.intern(self, key, definition)

    def _reserve_container_name(self, name: str) -> None:
        if not isinstance(name, str):
            raise TypeError("name must be a string.")
        if name.startswith("__"):
            raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
        if name in self._registry or name in self._container_names:
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        self._container_names.add(name)

    def _assert_names_available(self, *names: str) -> None:
        """Validate a batch of generated names without mutating the model."""
        seen: set[str] = set()
        for name in names:
            if not isinstance(name, str):
                raise TypeError("name must be a string.")
            if name.startswith("__"):
                raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
            if name in seen or name in self._registry or name in self._container_names:
                raise ValueError(f"Identifier '{name}' is already registered in this model.")
            seen.add(name)

    @staticmethod
    def _validate_size(value: int, label: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{label} must be an integer.")
        if value < 0:
            raise ValueError(f"{label} must be non-negative.")

    @staticmethod
    def _validate_int_domain(lb: int, ub: int) -> None:
        if isinstance(lb, bool) or isinstance(ub, bool) or not isinstance(lb, int) or not isinstance(ub, int):
            raise TypeError("lb and ub must be ints")
        if lb > ub:
            raise ValueError("Integer domain requires lb <= ub.")

    @staticmethod
    def _validate_enum_domain(choices: Sequence[str | int], nullable: bool) -> None:
        _validate_enum_choices(choices, nullable)

    @staticmethod
    def _validate_int_set_domain(
        *, lb: Optional[int], ub: Optional[int], values: Optional[Sequence[int]]
    ) -> None:
        range_spec = lb is not None or ub is not None
        values_spec = values is not None
        if range_spec == values_spec:
            raise ValueError("int_set() expects exactly one domain specification: (lb, ub) or values.")
        if values_spec:
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise TypeError("int_set(values=...) expects a sequence of integers.")
            if any(isinstance(v, bool) or not isinstance(v, int) for v in values):
                raise TypeError("int_set(values=...) expects integers.")
            return
        if isinstance(lb, bool) or not isinstance(lb, int) or isinstance(ub, bool) or not isinstance(ub, int):
            raise TypeError("int_set(lb=..., ub=...) expects integer bounds.")
        if lb > ub:
            raise ValueError("int_set() requires lb <= ub.")

    def _new_literal_pair(self, name: str, *, var_id: int | None = None, evaluate=None) -> Literal:
        if var_id is None:
            id_ = self._next_id
            # A live MaxSAT backend may own auxiliary IDs outside the model's
            # literal registry. Keep future model literals above them.
            if self._inc_state.bound:
                inc_state = self._inc_state
                id_ = max(id_, int(inc_state.ip_next_vid) + 1)
        else:
            id_ = int(var_id)
        if id_ <= 0:
            raise ValueError("Variable id must be positive.")
        if id_ in self._lits_by_id or (
            var_id is not None and id_ in self._intvar_threshold_owner_by_litid
        ):
            raise ValueError(f"Variable id {id_} is already allocated.")
        self._next_id = max(self._next_id, id_ + 1)
        if evaluate is None:
            pos = Literal(self, id_, name, True)
            neg = Literal(self, id_, name, False)
        else:
            pos = _PredicateLiteral(self, id_, name, True, evaluate)
            neg = _PredicateLiteral(self, id_, name, False, evaluate)
        pos._link_negation(neg)
        neg._link_negation(pos)
        self._lits_by_id[id_] = pos
        return pos

    def _reserve_literal_ids_up_to(self, var_id: int) -> None:
        if int(var_id) > 0:
            self._next_id = max(self._next_id, int(var_id) + 1)

    def _get_bool_constant_literal(self, value: bool) -> Literal:
        cached = self._const_lits.get(bool(value))
        if cached is not None:
            return cached

        name = "__true" if value else "__false"
        # Internal reserved names bypass public reservation checks.
        if name in self._registry or name in self._container_names:
            # Defensive: if a collision exists something already corrupted the model.
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        lit = self._new_literal_pair(name)
        self._registry[name] = lit
        self._const_lits[bool(value)] = lit

        # Define the literal's truth value in the hard constraints:
        #   __true  is forced true
        #   __false is forced false
        self._hard.append((self._lit_to_dimacs(lit if value else ~lit),))
        return lit

    def _top_id(self) -> int:
        return self._next_id - 1

    def _lit_to_dimacs(self, lit: Literal) -> int:
        return lit.id if lit.polarity else -lit.id

    def _dimacs_to_lit(self, dim: int) -> Literal:
        if not isinstance(dim, int) or dim == 0:
            raise ValueError("DIMACS literal must be a non-zero int.")
        base = self._get_or_make_aux_literal(abs(int(dim)))
        return base if int(dim) > 0 else ~base

    def _coerce_assumption_literal(self, a) -> int:
        if isinstance(a, bool):
            raise TypeError("Assumptions do not accept bool values; use int/literal/term.")
        if isinstance(a, Literal):
            if a._model is not self:
                raise ValueError("Variables belong to different models.")
            return self._lit_to_dimacs(a)
        if isinstance(a, Term):
            lit = a.literal
            if lit._model is not self:
                raise ValueError("Variables belong to different models.")
            c = a.coefficient
            if c == 1:
                return self._lit_to_dimacs(lit)
            if c == -1:
                return self._lit_to_dimacs(~lit)
            raise TypeError("Assumption Term must be a unit term with coefficient +1 or -1.")
        if isinstance(a, int):
            if a == 0:
                raise ValueError("DIMACS assumption literal cannot be 0.")
            return int(a)
        raise TypeError("Each assumption must be an int, Literal, or unit Term.")

    def _coerce_assumptions(self, assumptions: Optional[Sequence[object]]) -> list[int]:
        if assumptions is None:
            return []
        dims = [self._coerce_assumption_literal(a) for a in assumptions]
        if any(abs(dim) in self._inc_state.relaxation_ids for dim in dims):
            raise ValueError("Assumptions cannot reference live solver relaxation variables.")
        # Reserve raw DIMACS IDs before compiling pending clauses or allocating
        # relaxation variables. Validate the entire list before mutating state.
        self._reserve_literal_ids_up_to(max(map(abs, dims), default=0))
        return dims

    def _get_or_make_aux_literal(self, var_id: int) -> Literal:
        if var_id <= 0:
            raise ValueError("Variable id must be positive")
        existing = self._find_literal_by_id(var_id)
        if existing is not None:
            return existing
        self._reserve_literal_ids_up_to(var_id)
        name = self._reserve_name(None)
        return self._new_literal_pair(name, var_id=var_id)

    def _find_literal_by_id(self, var_id: int) -> Optional[Literal]:
        """Find an ordinary literal or materialize one from a reserved range."""
        lit = self._lits_by_id.get(var_id)
        if lit is not None:
            return lit
        info = self._intvar_threshold_owner_by_litid.get(var_id)
        if info is None:
            return None
        owner, index = info
        return owner._threshold_lits[index]

    def _equiv_literals_group(self, a: Literal, b: Literal) -> ClauseGroup:
        """Return a constant-folded literal equivalence ``a <-> b``."""
        true_lit = self._const_lits.get(True)
        false_lit = self._const_lits.get(False)
        if a is b:
            return ClauseGroup(self, [])
        if true_lit is not None and a is true_lit:
            if b is true_lit:
                return ClauseGroup(self, [])
            if false_lit is not None and b is false_lit:
                return ClauseGroup(self, [Clause(self, [])])
            return ClauseGroup(self, [Clause(self, [b])])
        if false_lit is not None and a is false_lit:
            if true_lit is not None and b is true_lit:
                return ClauseGroup(self, [Clause(self, [])])
            if b is false_lit:
                return ClauseGroup(self, [])
            return ClauseGroup(self, [Clause(self, [~b])])
        if true_lit is not None and b is true_lit:
            return ClauseGroup(self, [Clause(self, [a])])
        if false_lit is not None and b is false_lit:
            return ClauseGroup(self, [Clause(self, [~a])])
        return ClauseGroup(self, [Clause(self, [~a, b]), Clause(self, [~b, a])])

    def _cnfplus_to_clausegroup(self, cnf) -> ClauseGroup:
        # PySAT returns CNFPlus; for now we only support the clause list part.
        if not hasattr(cnf, "clauses") or not hasattr(cnf, "nv"):
            raise TypeError("CNF-like object must provide 'clauses' and 'nv'.")
        raw_clauses = cnf.clauses
        max_var = int(cnf.nv or 0)
        if max_var <= 0 and len(raw_clauses) > 0:
            raise ValueError("CNF-like object must provide positive 'nv' when clauses are present.")
        if max_var > 0:
            self._reserve_literal_ids_up_to(max_var)
        if self._debug_level >= self.DEBUG_VERBOSE:
            self._debug(self.DEBUG_VERBOSE, f"cnfplus->clauses count={len(raw_clauses)}")
            for i, c in enumerate(raw_clauses):
                self._debug(self.DEBUG_VERBOSE, f"  clause[{i}]={self._clause_to_dimacs_list(c)}")
        return ClauseGroup._from_dimacs_trusted(self, raw_clauses)

    def _compiled_pb_from_encoding(self, encoding: EncodedConstraint) -> CompiledConstraint:
        group = self._cnfplus_to_clausegroup(encoding)
        return CompiledConstraint.from_group(group, encoding.enforcement_rows)

    def _register_literal_definition(self, lit: Literal, group: ClauseGroup) -> None:
        self._definitions.register(self, lit, group)

    def _ensure_literal_def_realized(self, lit: Literal) -> None:
        self._definitions.realize(self, lit)

    def _ensure_all_pending_literal_defs_realized(self) -> None:
        self._definitions.realize_all(self)

    def _ensure_deferred_defs_in_group(self, group: Iterable[Sequence[int]]) -> None:
        self._definitions.realize_in(self, group)

    @property
    def _pending_literal_defs(self):
        return self._definitions.pending

    @property
    def _realized_literal_defs(self):
        return self._definitions.realized

    @property
    def _canonical_internal_lits(self):
        return self._definitions.canonical

    def _register_clausegroup_structure(self, group: ClauseGroup) -> None:
        for amo_group in group._amo_groups:
            self._register_amo_group(amo_group, exactly_one=False)
        for eo_group in group._eo_groups:
            self._register_amo_group(eo_group, exactly_one=True)

    def _predicate_bool(self, evaluate, name: Optional[str] = None) -> Literal:
        final_name = self._reserve_name(name)
        lit = self._new_literal_pair(final_name, evaluate=evaluate)
        self._registry[final_name] = lit
        return lit

    def enum(self, name: str, choices: Sequence[str | int], nullable: bool = False) -> EnumVar:
        """Create an enum variable with the given choices.

        Non-nullable enums are exactly-one; nullable enums are at-most-one and
        decode to ``None`` when no choice is selected.
        """
        self._validate_enum_domain(choices, nullable)
        self._reserve_container_name(name)
        return EnumVar(self, name, choices=choices, nullable=nullable)

    def int_set(
        self,
        name: str,
        *,
        lb: Optional[int] = None,
        ub: Optional[int] = None,
        values: Optional[Sequence[int]] = None,
    ) -> IntSetVar:
        """Create an integer set variable over a finite universe.

        Exactly one domain specification must be provided:
            * ``lb``/``ub`` inclusive range
            * explicit ``values`` sequence
        """
        self._validate_int_set_domain(lb=lb, ub=ub, values=values)
        values_spec = values is not None

        if values_spec:
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise TypeError("int_set(values=...) expects a sequence of integers.")
            universe: list[int] = []
            seen: set[int] = set()
            for v in values:
                if isinstance(v, bool) or not isinstance(v, int):
                    raise TypeError("int_set(values=...) expects integers.")
                iv = int(v)
                if iv in seen:
                    continue
                seen.add(iv)
                universe.append(iv)
            universe.sort()
        else:
            if isinstance(lb, bool) or not isinstance(lb, int):
                raise TypeError("int_set(lb=..., ub=...) expects integer bounds.")
            if isinstance(ub, bool) or not isinstance(ub, int):
                raise TypeError("int_set(lb=..., ub=...) expects integer bounds.")
            if int(lb) > int(ub):
                raise ValueError("int_set() requires lb <= ub.")
            universe = list(range(int(lb), int(ub) + 1))

        self._reserve_container_name(name)
        return IntSetVar(self, name, universe)

    @cached_operation()
    def power(self, base, exponent):
        """Return a lazy integer power with a nonnegative constant exponent."""
        from .expressions import PowerExpr
        if isinstance(exponent, bool) or not isinstance(exponent, Integral) or exponent < 0:
            raise ValueError("Power requires a nonnegative integer exponent.")
        if isinstance(base, _LazyIntExpr):
            _ensure_model(self, base)
            source = base
        else:
            source = self.as_int(int(base) if isinstance(base, Integral) else base)
        if isinstance(source, PowerExpr):
            return PowerExpr(source._src, source._exponent * int(exponent))
        return PowerExpr(source, int(exponent))

    def product(self, x, y, name: Optional[str] = None) -> IntVar:
        """Return the exact product of two bounded integer expressions.

        Boolean factors use direct gating.
        """
        from ._nonlinear import product
        return product(self, x, y, name=name)

    def abs(self, expr, name: Optional[str] = None) -> IntVar:
        """Return an exact absolute-value integer, independent of the objective.

        ``abs(expr)`` is the lazy equivalent. Known signs fold to a linear
        expression; mixed signs use two guarded equalities.
        """
        from ._nonlinear import absolute
        return absolute(self, expr, name=name)

    @cached_operation(normalize={"x": _realize_integer_source})
    def floor_div(self, x: IntVar | _LazyIntExpr, divisor: int, name: Optional[str] = None) -> IntVar:
        """Materialize a quotient integer ``x // divisor`` using ladder threshold ties."""
        if isinstance(x, _LazyIntExpr):
            x = x._realize()
        if x._model is not self:
            raise ValueError("Variables belong to different models.")
        if isinstance(divisor, bool):
            raise ValueError("Divisor must be strictly positive.")
        if not isinstance(divisor, int):
            raise TypeError("Divisor must be an integer.")
        if divisor <= 0:
            raise ValueError("Divisor must be strictly positive.")
        if divisor == 1:
            return x if name is None else IntVar._from_offset(x, 0, name)

        out_lb = x.lb // divisor
        out_ub = x.ub // divisor
        out_name = self._reserve_name(None) if name is None else name
        self._reserve_container_name(out_name)
        out = IntVar(self, out_name, lb=out_lb, ub=out_ub)

        if x._binary_primary or out._binary_primary:
            if out_lb != out_ub:
                remainder = self.int(self._reserve_name(None), 0, divisor - 1)
                definition = self._compile_pb_compare(
                    PBExpr.from_item(x), "==", PBExpr.from_item(divisor * out + remainder)
                )
                out._register_value_definition(definition)
            return out

        clauses = []
        for q_val in range(out.lb + 1, out.ub + 1):
            q_lit = out.__ge__(q_val)
            x_lit = x.__ge__(q_val * divisor)
            clauses.extend(self._equiv_literals_group(q_lit, x_lit)._enforcement_rows())
        if clauses:
            self._register_literal_definition(out._threshold_lits[0], ClauseGroup(self, clauses))
        return out

    def _trunc_div_operand(self, x: IntVar | _LazyIntExpr, divisor: int, name: Optional[str]) -> IntVar:
        if not isinstance(divisor, int):
            raise TypeError("Divisor must be an integer.")
        if isinstance(divisor, bool) or divisor == 0:
            raise ValueError("Divisor must be a nonzero integer.")
        if not isinstance(x, (IntVar, _LazyIntExpr)):
            raise TypeError("Dividend must be an integer variable or derived integer expression.")
        _ensure_model(self, x)
        if name is None:
            return _realize_integer_source(x)
        # A lazy dividend can allocate anonymous names while it is realized.
        self._reserve_container_name(name)
        try:
            return _realize_integer_source(x)
        finally:
            self._container_names.remove(name)

    def _new_trunc_remainder(self, x: IntVar, magnitude: int, name: Optional[str]) -> IntVar:
        lb = max(min(x.lb, 0), 1 - magnitude)
        ub = min(max(x.ub, 0), magnitude - 1)
        return self.int(self._reserve_name(name), lb, ub)

    @staticmethod
    def supports_variable_divisor(lower: int, upper: int) -> bool:
        """Return whether native truncating arithmetic handles this divisor domain."""
        from ._partial_integer import supports_divisor_domain
        return supports_divisor_domain(lower, upper)

    @cached_operation()
    def trunc_div(self, x: IntVar | _LazyIntExpr, divisor: int | IntVar, name: Optional[str] = None):
        """Return the quotient rounded toward zero, partial for a variable divisor."""
        if isinstance(divisor, IntVar):
            if name is not None:
                raise ValueError("A variable-divisor expression cannot be named.")
            from ._partial_integer import variable_trunc
            return variable_trunc(self, _realize_integer_source(x), divisor, remainder=False)
        x = self._trunc_div_operand(x, divisor, name)
        if divisor == -1:
            return self.scale(x, -1, name=name)
        if divisor > 1:
            from ._binary_integer import zero_based_slice
            sliced = zero_based_slice(x, divisor, remainder=False, name=name)
            if sliced is not None:
                return sliced
        if divisor == 1 or (divisor > 0 and x.lb >= 0):
            return self.floor_div(x, divisor, name=name)

        magnitude = abs(divisor)
        lb = _trunc_quotient(x.lb, magnitude)
        ub = _trunc_quotient(x.ub, magnitude)
        if divisor < 0:
            lb, ub = -ub, -lb
        out = self.int(self._reserve_name(name), lb, ub)
        if lb == ub:
            return out

        if x._binary_primary or out._binary_primary:
            remainder = self._new_trunc_remainder(x, magnitude, None)
            definition = self._compile_pb_compare(
                PBExpr.from_item(x), "==", PBExpr.from_item(divisor * out + remainder)
            )
            if x.lb < 0 < x.ub:
                nonnegative = x >= 0
                definition = definition & ClauseGroup(self, [
                    Clause(self, [~nonnegative, remainder >= 0]),
                    Clause(self, [nonnegative, remainder <= 0]),
                ])
        else:
            rows = []
            for cut in range(lb + 1, ub + 1):
                # The quotient toward zero is zero on [1 - magnitude, magnitude - 1].
                positive_cut = cut if divisor > 0 else 1 - cut
                boundary = positive_cut * magnitude
                if positive_cut <= 0:
                    boundary -= magnitude - 1
                source = x >= boundary if divisor > 0 else x < boundary
                rows.extend(self._equiv_literals_group(out >= cut, source)._enforcement_rows())
            definition = ClauseGroup(self, rows)
        out._register_value_definition(definition)
        return out

    @cached_operation()
    def trunc_mod(self, x: IntVar | _LazyIntExpr, divisor: int | IntVar, name: Optional[str] = None):
        """Return the remainder from truncating division, with the sign of the dividend."""
        if isinstance(divisor, IntVar):
            if name is not None:
                raise ValueError("A variable-divisor expression cannot be named.")
            from ._partial_integer import variable_trunc
            return variable_trunc(self, _realize_integer_source(x), divisor, remainder=True)
        x = self._trunc_div_operand(x, divisor, name)
        magnitude = abs(divisor)
        if magnitude > 1:
            from ._binary_integer import zero_based_slice
            sliced = zero_based_slice(x, magnitude, remainder=True, name=name)
            if sliced is not None:
                return sliced
        if x.lb >= 0 or magnitude == 1:
            return self.modulo(x, magnitude, name=name)

        lb_quotient = _trunc_quotient(x.lb, magnitude)
        if lb_quotient == _trunc_quotient(x.ub, magnitude):
            if lb_quotient == 0 and name is None:
                return x
            return IntVar._from_offset(x, -lb_quotient * magnitude, self._reserve_name(name))

        out = self._new_trunc_remainder(x, magnitude, name)
        quotient = self.trunc_div(x, magnitude)
        definition = self._compile_pb_compare(
            PBExpr.from_item(x), "==", PBExpr.from_item(magnitude * quotient + out)
        )
        out._register_value_definition(definition)
        return out

    @cached_operation(normalize={"x": _realize_integer_source})
    def scale(self, x: IntVar | _LazyIntExpr, factor: int, name: Optional[str] = None) -> IntVar:
        """Materialize a scaled integer ``x * factor`` using ladder threshold ties."""
        if isinstance(x, _LazyIntExpr):
            x = x._realize()
        if x._model is not self:
            raise ValueError("Variables belong to different models.")
        if isinstance(factor, bool):
            raise ValueError("Scale factor must be strictly positive.")
        if not isinstance(factor, int):
            raise TypeError("Scale factor must be an integer.")
        if factor == 0:
            raise ValueError("Scale factor must be nonzero.")
        if factor == 1:
            return x if name is None else IntVar._from_offset(x, 0, name)

        out_lb = min(x.lb * factor, x.ub * factor)
        out_ub = max(x.lb * factor, x.ub * factor)
        out_name = self._reserve_name(None) if name is None else name
        self._reserve_container_name(out_name)
        out = IntVar(self, out_name, lb=out_lb, ub=out_ub)

        if x._binary_primary or out._binary_primary:
            if out_lb != out_ub:
                out._register_value_definition(self._compile_pb_compare(
                    PBExpr.from_item(out), "==", PBExpr.from_item(factor * x)
                ))
            return out

        clauses = []
        for k in range(x.lb + 1, x.ub + 1):
            xk = x.__ge__(k) if factor > 0 else x.__lt__(k)

            # Reverse the input cuts for negative factors.
            up_q = factor * k if factor > 0 else factor * (k - 1)
            if out.lb < up_q <= out.ub:
                out_up = out.__ge__(up_q)
                clauses.append(Clause(self, [~xk, out_up]))

            # Exclude output values between adjacent scaled input values.
            gap_q = factor * (k - 1) + 1 if factor > 0 else factor * k + 1
            if out.lb < gap_q <= out.ub:
                out_gap = out.__ge__(gap_q)
                clauses.append(Clause(self, [~out_gap, xk]))
        if clauses:
            self._register_literal_definition(out._threshold_lits[0], ClauseGroup(self, clauses))
        return out

    @cached_operation(normalize={"x": _realize_integer_source})
    def modulo(self, x: IntVar | _LazyIntExpr, divisor: int, name: Optional[str] = None) -> IntVar:
        """Return ``x % divisor`` for a strictly positive integer divisor."""
        if isinstance(divisor, bool):
            raise ValueError("Divisor must be strictly positive.")
        if not isinstance(divisor, int):
            raise TypeError("Divisor must be an integer.")
        if divisor <= 0:
            raise ValueError("Divisor must be strictly positive.")
        _ensure_model(self, x)
        expr = ModExpr(x, divisor)
        if name is not None:
            self._assert_names_available(name)
        if isinstance(x, _LazyIntExpr):
            x = x._realize()
        quotient = x.lb // divisor
        if quotient == x.ub // divisor:
            offset = -quotient * divisor
            if offset == 0 and name is None:
                return x
            out_name = self._reserve_name(None) if name is None else name
            return IntVar._from_offset(x, offset, out_name)
        out_name = self._reserve_name(None) if name is None else name
        out = self.int(out_name, expr.lb, expr.ub)
        if out.lb == out.ub:
            return out
        if x._binary_primary or out._binary_primary:
            division_var = self.int(self._reserve_name(None), x.lb // divisor, x.ub // divisor)
            out._register_value_definition(self._compile_pb_compare(
                PBExpr.from_item(x), "==", PBExpr.from_item(divisor * division_var + out)
            ))
            return out
        clauses = []
        # An input value is the interval between two neighboring thresholds.
        # Tie that interval directly to its remainder, without a quotient or PB sum.
        for value in range(x.lb, x.ub + 1):
            guard = []
            if value > x.lb:
                guard.append(x < value)
            if value < x.ub:
                guard.append(x >= value + 1)
            remainder = value % divisor
            if remainder > out.lb:
                clauses.append(Clause(self, [*guard, out >= remainder]))
            if remainder < out.ub:
                clauses.append(Clause(self, [*guard, out <= remainder]))
        self &= ClauseGroup(self, clauses)
        return out

    @cached_operation(normalize={"items": tuple}, unordered=("items",))
    def _build_int_aggregate_extreme(self, items: Sequence[IntVar], kind: str, name: Optional[str] = None) -> IntVar:
        if not items:
            raise ValueError(f"Cannot compute {kind} of an empty IntVector.")
        if kind == "max":
            if any(not isinstance(item, (IntVar, Literal, int)) for item in items):
                raise TypeError("max requires IntVar items, Boolean literals, or integer constants.")
            if any(getattr(item, "_model", self) is not self for item in items):
                raise ValueError("Variables belong to different models.")
            items = tuple(self.as_int(item) for item in items)
        elif any(not isinstance(item, IntVar) for item in items):
            raise TypeError(f"{kind} requires IntVar items.")
        if any(item._model is not self for item in items):
            raise ValueError("Variables belong to different models.")
        if len(items) == 1:
            return items[0]
        items = tuple({id(item): item for item in items}.values())
        if len(items) == 1:
            return items[0] if name is None else IntVar._from_offset(items[0], 0, name)

        assert kind in {"max", "min"}, f"Unknown extreme kind {kind!r}"
        if kind == "max":
            out_lb = max(x.lb for x in items)
            out_ub = max(x.ub for x in items)
            winner = max(items, key=lambda x: x.lb)
            determined = all(x is winner or x.ub <= winner.lb for x in items)
        else:
            out_lb = min(x.lb for x in items)
            out_ub = min(x.ub for x in items)
            winner = min(items, key=lambda x: x.ub)
            determined = all(x is winner or x.lb >= winner.ub for x in items)
        if determined:
            return winner if name is None else IntVar._from_offset(winner, 0, name)
        out_name = self._reserve_name(None) if name is None else name
        z = self.int(out_name, lb=out_lb, ub=out_ub)
        is_max = kind == "max"
        if z._binary_primary or any(x._binary_primary for x in items):
            witnesses = []
            for item in items:
                self &= (item <= z) if is_max else (z <= item)
                witness = self.bool()
                self &= (z == item).only_if(witness)
                witnesses.append(witness)
            self &= Clause(self, witnesses)
            return z
        for k in range(z.lb + 1, z.ub + 1):
            zk = z >= k
            sources = [x >= k for x in items if x.lb < k <= x.ub]
            for source in sources:
                self._hard.append(Clause(self, [~source, zk] if is_max else [~zk, source]))
            reverse = [~zk, *sources] if is_max else [zk, *(~source for source in sources)]
            self._hard.append(Clause(self, reverse))
        return z

    def _build_int_aggregate_bound(self, items: Sequence[IntVar], kind: str, name: Optional[str] = None) -> IntVar:
        if not items:
            raise ValueError(f"Cannot compute {kind} of an empty IntVector.")
        if any(not isinstance(item, IntVar) for item in items):
            raise TypeError(f"{kind} requires IntVar items.")
        if any(item._model is not self for item in items):
            raise ValueError("Variables belong to different models.")
        assert kind in {"upper_bound", "lower_bound"}, f"Unknown one-sided bound kind {kind!r}"
        if kind == "upper_bound":
            out_lb = max(x.lb for x in items)
            out_ub = max(x.ub for x in items)
        else:
            out_lb = min(x.lb for x in items)
            out_ub = min(x.ub for x in items)
        out_name = self._reserve_name(None) if name is None else name
        z = self.int(out_name, lb=out_lb, ub=out_ub)
        for item in items:
            left, right = (item, z) if kind == "upper_bound" else (z, item)
            self._hard.extend(left._order_implications(right)._enforcement_rows())
        return z

    def max(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize the maximum of integer inputs, including lazy operations."""
        items = tuple(vec_or_items._items) if isinstance(vec_or_items, IntVector) else tuple(vec_or_items)
        if any(not isinstance(item, (IntVar, Literal, int, _LazyIntExpr)) for item in items):
            raise TypeError("max requires integer variables, Boolean literals, constants, or lazy integer operations.")
        if any(getattr(item, "_model", self) is not self for item in items):
            raise ValueError("Variables belong to different models.")
        if len(items) > 1 and name is not None:
            self._assert_names_available(name)
        items = tuple(_realize_integer_source(item) for item in items)
        return self._build_int_aggregate_extreme(items, "max", name=name)

    def min(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize exact minimum over an IntVector or IntVar sequence."""
        items = tuple(vec_or_items._items) if isinstance(vec_or_items, IntVector) else tuple(vec_or_items)
        return self._build_int_aggregate_extreme(items, "min", name=name)

    def upper_bound(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize one-sided aggregate constrained to be >= all vector items."""
        items = tuple(vec_or_items._items) if isinstance(vec_or_items, IntVector) else tuple(vec_or_items)
        return self._build_int_aggregate_bound(items, "upper_bound", name=name)

    def lower_bound(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize one-sided aggregate constrained to be <= all vector items."""
        items = tuple(vec_or_items._items) if isinstance(vec_or_items, IntVector) else tuple(vec_or_items)
        return self._build_int_aggregate_bound(items, "lower_bound", name=name)

    def bool_vector(self, name: str, length: int) -> BoolVector:
        """Create a vector of Boolean literals."""
        self._validate_size(length, "length")
        self._assert_names_available(name, *(f"{name}[{i}]" for i in range(length)))
        self._reserve_container_name(name)
        return BoolVector(self, name, [self.bool(f"{name}[{i}]") for i in range(length)])

    def as_int(self, value: IntVar | Literal | int | bool) -> IntVar:
        """Return an integer interpretation, reusing Boolean literals as 0/1.

        Integer variables are returned unchanged; constants become fixed-domain
        integers. Conversion adds no SAT variables or constraints.
        """
        if isinstance(value, (IntVar, Literal)):
            if value._model is not self:
                raise ValueError("Integer conversion requires an object from this model.")
            if isinstance(value, IntVar):
                return value
            return self._as_int_view(value)
        if isinstance(value, int):
            return self._as_int_view(int(value))
        raise TypeError("as_int() expects an IntVar, Literal, integer, or Boolean constant.")

    @cached_operation()
    def _as_int_view(self, value: Literal | int) -> IntVar:
        if isinstance(value, Literal):
            return IntVar._from_bool(value)
        return IntVar(self, f"as_int({value})", value, value)

    def int_vector(self, name: str, length: int, lb: int, ub: int) -> IntVector:
        """Create a vector of bounded integers sharing the same domain."""
        self._validate_size(length, "length")
        self._validate_int_domain(lb, ub)
        self._assert_names_available(name, *(f"{name}[{i}]" for i in range(length)))
        self._reserve_container_name(name)
        return IntVector(self, name, [self.int(f"{name}[{i}]", lb=lb, ub=ub) for i in range(length)])

    def enum_vector(self, name: str, length: int, choices: Sequence[str | int], nullable: bool = False) -> EnumVector:
        """Create a vector of enum variables."""
        self._validate_size(length, "length")
        self._validate_enum_domain(choices, nullable)
        self._assert_names_available(name, *(f"{name}[{i}]" for i in range(length)))
        self._reserve_container_name(name)
        return EnumVector(self, name, [self.enum(f"{name}[{i}]", choices=choices, nullable=nullable) for i in range(length)])

    def int_set_vector(
        self,
        name: str,
        length: int,
        *,
        lb: Optional[int] = None,
        ub: Optional[int] = None,
        values: Optional[Sequence[int]] = None,
    ) -> IntSetVector:
        """Create a vector of integer set variables with shared universe specification."""
        self._validate_size(length, "length")
        self._validate_int_set_domain(lb=lb, ub=ub, values=values)
        self._assert_names_available(name, *(f"{name}[{i}]" for i in range(length)))
        self._reserve_container_name(name)
        return IntSetVector(
            self,
            name,
            [
                self.int_set(f"{name}[{i}]", lb=lb, ub=ub, values=values)
                for i in range(length)
            ],
        )

    def bool_dict(self, name: str, keys: Sequence) -> BoolDict:
        """Create a keyed dictionary of Boolean literals."""
        if not isinstance(keys, Sequence):
            raise TypeError("keys must be a sequence.")
        keys = list(keys)
        self._assert_names_available(name, *(f"{name}[{k!r}]" for k in keys))
        self._reserve_container_name(name)
        return BoolDict(self, name, {k: self.bool(f"{name}[{k!r}]") for k in keys})

    def int_dict(self, name: str, keys: Sequence, lb: int, ub: int) -> IntDict:
        """Create a keyed dictionary of bounded integers."""
        self._validate_int_domain(lb, ub)
        if not isinstance(keys, Sequence):
            raise TypeError("keys must be a sequence.")
        keys = list(keys)
        self._assert_names_available(name, *(f"{name}[{k!r}]" for k in keys))
        self._reserve_container_name(name)
        return IntDict(self, name, {k: self.int(f"{name}[{k!r}]", lb=lb, ub=ub) for k in keys})

    def enum_dict(self, name: str, keys: Sequence, choices: Sequence[str | int], nullable: bool = False) -> EnumDict:
        """Create a keyed dictionary of enum variables."""
        self._validate_enum_domain(choices, nullable)
        if not isinstance(keys, Sequence):
            raise TypeError("keys must be a sequence.")
        keys = list(keys)
        self._assert_names_available(name, *(f"{name}[{k!r}]" for k in keys))
        self._reserve_container_name(name)
        return EnumDict(
            self,
            name,
            {k: self.enum(f"{name}[{k!r}]", choices=choices, nullable=nullable) for k in keys},
        )

    def int_set_dict(
        self,
        name: str,
        keys: Sequence,
        *,
        lb: Optional[int] = None,
        ub: Optional[int] = None,
        values: Optional[Sequence[int]] = None,
    ) -> IntSetDict:
        """Create a keyed dictionary of integer set variables."""
        self._validate_int_set_domain(lb=lb, ub=ub, values=values)
        if not isinstance(keys, Sequence):
            raise TypeError("keys must be a sequence.")
        keys = list(keys)
        self._assert_names_available(name, *(f"{name}[{k!r}]" for k in keys))
        self._reserve_container_name(name)
        return IntSetDict(
            self,
            name,
            {
                k: self.int_set(f"{name}[{k!r}]", lb=lb, ub=ub, values=values)
                for k in keys
            },
        )

    def int_matrix(self, name: str, rows: int, cols: int, lb: int, ub: int) -> IntMatrix:
        """Create an integer matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._validate_int_domain(lb, ub)
        self._assert_names_available(name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols)))
        self._reserve_container_name(name)
        return IntMatrix(self, name, rows=rows, cols=cols, lb=lb, ub=ub)

    def interval(self, name: str, *, start: int, duration: int, end: int) -> IntervalVar:
        """Create a fixed-duration interval with inclusive latest-end horizon.

        Args:
            name: User-facing interval identifier.
            start: Earliest start time (inclusive).
            duration: Positive fixed duration.
            end: Latest end time (inclusive).
        """
        if (
            isinstance(start, bool) or isinstance(duration, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(duration, int) or not isinstance(end, int)
        ):
            raise TypeError("Interval bounds and duration must be ints")
        if duration <= 0:
            raise ValueError("Interval duration must be positive")
        if end < start + duration:
            raise ValueError("Interval horizon is too small for the given duration")
        self._assert_names_available(name, f"{name}.start", f"{name}.end")
        self._reserve_container_name(name)
        return IntervalVar(self, name, start=start, duration=duration, end=end)

    def count(self, literals: Iterable[Literal]) -> IncrementalCount:
        """Return a reusable, incrementally encoded Boolean count."""
        return IncrementalCount(self, literals)

    @cached_operation(normalize={"items": tuple}, unordered=("items",))
    def sum_var(self, items: Sequence[IntVar | Literal], name: Optional[str] = None) -> IntVar:
        """Return one ``IntVar`` equal to the sum of integers and Boolean literals.

        Boolean counts are encoded directly. Wider integers are merged in
        order of increasing domain width.
        """
        operands = list(items)
        if not operands:
            raise ValueError("sum_var() cannot sum an empty sequence.")
        _ensure_model(self, *operands)
        if any(not isinstance(x, (IntVar, Literal)) for x in operands):
            raise TypeError("sum_var() expects IntVar or Literal items.")
        items_list = [self.as_int(x) if isinstance(x, Literal) else x for x in operands]
        if len(items_list) == 1:
            return items_list[0]

        if name is not None:
            self._assert_names_available(*(f"{name}_step{i}" for i in range(len(items_list) - 1)))

        out_lb = sum(item.lb for item in items_list)
        out_ub = sum(item.ub for item in items_list)
        fixed_sum = sum(item.lb != item.ub for item in items_list) <= 1
        binary = not fixed_sum and (any(item._binary_primary for item in items_list) or (
            self._binary_min_domain is not None and out_ub - out_lb + 1 >= self._binary_min_domain
        ))
        if binary:
            out_name = f"{name}_step{len(items_list) - 2}" if name is not None else None
            out = self.int(self._reserve_name(out_name), out_lb, out_ub)
            self &= compile_binary_sum(self, [(item, 1) for item in items_list] + [(out, -1)], 0, "==")
            return out

        countable = all(item.ub - item.lb == 1 for item in items_list)
        if countable:
            expression = sum_expr(items_list)
            count = _EncoderDispatch._extract_unit_bool_sum_affine(
                self, expression._realize_int_terms(self)
            )
            countable = count is not None and len(count[0]) == len(items_list)
        compact = not fixed_sum and not countable and sum_tree_exceeds_limit(
            item.ub - item.lb for item in items_list
        )
        if countable or compact:
            out_name = f"{name}_step{len(items_list) - 2}" if name is not None else None
            out = self.int(
                self._reserve_name(out_name),
                lb=sum(item.lb for item in items_list),
                ub=sum(item.ub for item in items_list),
            )
            if compact:
                terms = [(item, 1) for item in items_list] + [(out, -1)]
                self &= compile_binary_sum(self, terms, 0, "==")
            else:
                self &= out == expression
            return out

        from heapq import heapify, heappop, heappush

        def _ladder_width(v: IntVar) -> int:
            return v.ub - v.lb

        heap: list[tuple[int, int, IntVar]] = [
            (_ladder_width(v), idx, v) for idx, v in enumerate(items_list)
        ]
        heapify(heap)
        step = 0
        next_idx = len(heap)
        while len(heap) > 1:
            _wa, _ia, a = heappop(heap)
            _wb, _ib, b = heappop(heap)
            step_name = f"{name}_step{step}" if name is not None else None
            if a.lb == a.ub:
                merged = (b if a.lb == 0 and step_name is None else
                          IntVar._from_offset(b, a.lb, self._reserve_name(step_name)))
            else:
                merged = self.int(self._reserve_name(step_name),
                                  lb=a.lb + b.lb, ub=a.ub + b.ub)
                self &= (merged == (a + b))
            heappush(heap, (_ladder_width(merged), next_idx, merged))
            next_idx += 1
            step += 1

        return heap[0][2]

    def count_equal(self, items, value) -> PBExpr:
        """Return the number of items equal to an integer value or variable."""
        from ._globals import count_equal
        return count_equal(self, items, value)

    def among(self, items, values, *, backend="auto") -> PBExpr:
        """Count items in a set of integers.

        ``auto`` uses exact indicators, which yield a cardinality expression.
        ``threshold`` produces a linear expression in threshold literals, which
        can avoid membership variables for ladder-backed integers.
        """
        from ._globals import among
        return among(self, items, values, backend=backend)

    def gcc(self, items, values, occurrences, *, closed=False) -> ClauseGroup:
        """Constrain the occurrence count of each given value."""
        from ._globals import gcc
        return gcc(self, items, values, occurrences, closed=closed)

    def nvalue(self, items, *, excluded=()):
        """Return the number of distinct values, excluding the given values."""
        from ._globals import _integer_items, _values
        from .expressions import NValueExpr
        return NValueExpr(self, _integer_items(self, items), tuple(_values(excluded)))

    def reservoir(self, times, demands, min_capacity, max_capacity, *, presence=None) -> ClauseGroup:
        """Bound the level produced by simultaneous signed resource events.

        The level starts at zero. An absent event contributes nothing.
        """
        from ._globals import reservoir
        return reservoir(self, times, demands, min_capacity, max_capacity, presence)

    def inverse(self, forward, reverse) -> ClauseGroup:
        """Constrain two arrays to be inverse permutations of their indices."""
        from ._globals import inverse
        return inverse(self, forward, reverse)

    def xor(self, literals) -> ClauseGroup:
        """Require an odd number of the given Boolean literals to be true."""
        from ._globals import parity
        return parity(self, literals)

    def ite(self, condition, if_true, if_false) -> ClauseGroup:
        """Require the Boolean branch selected by the condition to be true."""
        from ._globals import if_then_else
        return if_then_else(self, condition, if_true, if_false)

    def all_equal(self, items) -> ClauseGroup:
        """Require all items to have the same value."""
        from ._globals import _group, _integer_items
        items = _integer_items(self, items)
        return _group(self, (items[0] == item for item in items[1:]))

    def increasing(self, items, *, strict=False) -> ClauseGroup:
        """Require increasing order, allowing ties unless strict is true."""
        from ._globals import _group, _integer_items
        items = _integer_items(self, items)
        if not strict and items:
            return self.vector(items).increasing()
        return _group(self, (left < right for left, right in zip(items, items[1:])))

    def decreasing(self, items, *, strict=False) -> ClauseGroup:
        """Require decreasing order, allowing ties unless strict is true."""
        return self.increasing(tuple(reversed(tuple(items))), strict=strict)

    def lex_chain(self, rows, *, strict=False) -> ClauseGroup:
        """Require consecutive rows to be in lexicographic order."""
        from ._globals import _group, _integer_items
        vectors = [IntVector(self, None, _integer_items(self, row)) for row in rows]
        return _group(self, (
            left.lexicographic_less_than(right) if strict else left.lexicographic_less_or_equal(right)
            for left, right in zip(vectors, vectors[1:])
        ))

    def all_equal_except(self, items, excluded=(0,)):
        """Return equality of all items whose values are not excluded.

        Post the returned constraint with ``model &=``. Excluded values may
        occur freely; conditional enforcement is supported with ``only_if``.
        """
        from ._globals import all_equal_except
        return all_equal_except(self, items, excluded)

    def all_different_except(self, items, excluded=(0,)):
        """Return distinctness except for repeatable excluded integer values.

        For example, ``all_different_except(items, excluded=(0,))`` allows
        repeated zeros but no repeated nonzero values.
        """
        from ._globals import all_different_except
        return all_different_except(self, items, excluded)

    def precedence(self, items, values):
        """Require earlier values to appear before later values.

        With ``values=[1, 2, 3]``, every occurrence of 2 must have a 1
        before it, and every occurrence of 3 must have a 2 before it.
        Values need not occur.
        """
        from ._globals import precedence
        return precedence(self, items, values)

    def circuit_arcs(self, arcs: Iterable[tuple[int | str, int | str, Literal | bool]]) -> ClauseGroup:
        """Require one directed tour visiting every node in the arc list.

        An arc is a triple ``(tail, head, selector)``. Self-loops must be false.
        Post with ``model &=`` or use ``.only_if(guard)`` for conditional posting.
        """
        from .globals.circuit_arc import circuit_arcs
        return circuit_arcs(self, arcs)

    def circuit(self, successors) -> ClauseGroup:
        """Require one tour through all indices using the given successors."""
        from ._globals import _integer_items
        from .globals.circuit_arc import circuit_successors
        return circuit_successors(self, _integer_items(self, successors))

    def element(self, items, index):
        """Return a partial zero-based element lookup."""
        return self.nd_element(items, (index,))

    def nd_element(self, array, indices):
        """Return a partial rectangular lookup with per-axis definedness."""
        from ._partial_integer import nd_element
        return nd_element(self, array, indices)

    def regular(self, items, transitions, start, accepting):
        """Require the integer sequence to be accepted by a finite automaton.

        Transitions are ``(source, value, target)`` triples, with integer
        labels. A path starts at ``start``, reads one value per item and ends
        in a state from ``accepting``.

        For example, accept two binary values with exactly one 1::

            model &= model.regular(
                x, [(0, 0, 0), (0, 1, 1), (1, 0, 1)], 0, [1]
            )
        """
        from ._globals import regular
        return regular(self, items, transitions, start, accepting)

    def mdd(self, items, transitions, start):
        """Require a path through a deterministic layered decision diagram.

        Transitions are ``(source, value, target)`` triples. Each layer
        corresponds to one integer item; the last layer has one terminal
        without outgoing edges.

        For two items, this diagram permits (0, 1) and (1, 0)::

            model &= model.mdd(
                x, [("r", 0, "a"), ("r", 1, "b"),
                    ("a", 1, "t"), ("b", 0, "t")], "r"
            )
        """
        from ._globals import mdd
        return mdd(self, items, transitions, start)

    def no_overlap(self, starts, durations, *, backend="auto", presence=None):
        """Require tasks with the given starts and durations not to overlap.

        Durations may be nonnegative integers or same-model IntVars.
        Tasks may touch; zero-duration tasks occupy no time.
        ``pairwise`` uses precedence disjunctions. The other modes share
        the load-based backends of :meth:`cumulative`.
        """
        starts = tuple(starts)
        return cumulative_constraint(self, starts, durations, [1] * len(starts), 1,
                                     backend=backend, presence=presence, no_overlap=True)

    def cumulative(
        self,
        starts: Sequence[IntVar],
        durations: Sequence[int | IntVar],
        demands: Sequence[int | IntVar],
        capacity: int | IntVar,
        *,
        backend: str = "auto",
        presence: Sequence[Literal | bool] | None = None,
    ) -> ClauseGroup:
        """Require total demand of running tasks not to exceed capacity.

        A task runs from its start (inclusive) to start + duration (exclusive).
        Post the returned constraint with ``model &=``.

        Durations, demands and capacity accept integers or same-model IntVars.
        Variable values must be nonnegative when the constraint holds; zero
        duration consumes no resource. With presence flags, an absent task
        contributes no demand and its duration and demand are unrestricted.

        ``time`` checks integer ticks in the start horizon, including for
        binary-backed starts. With fixed arguments and order-encoded starts,
        ``task`` checks the union of possible start ticks. With variable
        arguments or binary-backed starts it checks actual task starts.
        ``auto`` selects a strategy using the domains and encodings.
        """
        return cumulative_constraint(self, starts, durations, demands, capacity, backend=backend,
                                     presence=presence)

    def bool_matrix(self, name: str, rows: int, cols: int) -> BoolMatrix:
        """Create a Boolean matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._assert_names_available(name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols)))
        self._reserve_container_name(name)
        return BoolMatrix(self, name, rows=rows, cols=cols)

    def enum_matrix(self, name: str, rows: int, cols: int, choices: Sequence[str | int], nullable: bool = False) -> EnumMatrix:
        """Create an enum matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._validate_enum_domain(choices, nullable)
        self._assert_names_available(name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols)))
        self._reserve_container_name(name)
        return EnumMatrix(self, name, rows=rows, cols=cols, choices=choices, nullable=nullable)

    def vector(self, items: Sequence, name: str = "_view"):
        """Build a typed vector view from a homogeneous sequence of model objects.

        This is useful for arbitrary subsets (for example, Sudoku subgrids) that
        are not contiguous rows/columns.
        """
        items_list = list(items)
        if not items_list:
            raise ValueError("Model.vector() requires at least one item")
        model = _ensure_same_model(*items_list)
        if model is not self:
            raise ValueError("Vector items must belong to this model.")
        first = items_list[0]
        if all(isinstance(x, Literal) for x in items_list):
            return BoolVector(self, name, items_list)
        if all(isinstance(x, IntVar) for x in items_list):
            return IntVector(self, name, items_list)
        if all(isinstance(x, EnumVar) for x in items_list):
            return EnumVector(self, name, items_list)
        if all(isinstance(x, IntSetVar) for x in items_list):
            return IntSetVector(self, name, items_list)
        raise TypeError("Model.vector() requires homogeneous items of type Literal, IntVar, EnumVar, or IntSetVar.")

    def _table_enum_none_atom(self, item: "EnumVar") -> Literal:
        """Return the cached literal representing a nullable enum's ``None`` value."""
        if not item.nullable:
            raise ValueError("Table row uses None for a non-nullable enum.")
        _ensure_model(self, item)
        return item._none_indicator()

    def _table_normalize_value(self, item, value) -> object:
        """Validate and normalize a table cell without allocating literals."""
        if isinstance(item, Literal):
            if isinstance(value, bool):
                return bool(value)
            if isinstance(value, Integral) and int(value) in (0, 1):
                return bool(int(value))
            raise TypeError("Boolean table columns must contain bools or 0/1 integers.")
        if isinstance(item, IntVar):
            if isinstance(value, bool) or not isinstance(value, Integral):
                raise TypeError("Integer table columns must contain integers.")
            normalized = int(value)
            if normalized < item.lb or normalized > item.ub:
                return _TABLE_IMPOSSIBLE
            return normalized
        if isinstance(item, EnumVar):
            if value is None:
                if not item.nullable:
                    raise ValueError("Table row uses None for a non-nullable enum.")
                return None
            item._choice_literal(value)
            return value
        raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")

    def _table_value_atom(self, item, value) -> Literal | None:
        """Return the exact-value atom for one validated table cell.

        ``None`` signals a statically impossible integer row (an out-of-domain
        value), which the table compiler can discard without allocating any
        literals. Other invalid cells deliberately raise a useful API error.
        """
        normalized = self._table_normalize_value(item, value)
        if normalized is _TABLE_IMPOSSIBLE:
            return None
        if isinstance(item, Literal):
            return item if normalized else ~item
        if isinstance(item, IntVar):
            return item == normalized
        if isinstance(item, EnumVar):
            if normalized is None:
                return self._table_enum_none_atom(item)
            return item._choice_lits[normalized]
        raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")

    def table(self, items: Sequence, *, allowed: Iterable[Sequence]) -> ClauseGroup:
        """Return a constraint that allows only the given rows.

        Args:
            items: Boolean literals, bounded integers, or enum variables from
                this model. Mixed column types are supported.
            allowed: Iterable of rows. Every satisfying assignment must match
                one row after duplicate and impossible rows are removed.

        The encoder is chosen from the table size. Larger tables use row
        selectors and an at-least-one constraint. Supports ``.iff(literal)``
        and ``.implies(literal)`` as well as conditional enforcement.
        """
        return self._table(items, allowed)

    def short_table(self, items: Sequence, *, allowed: Iterable[Sequence]) -> ClauseGroup:
        """Return a table constraint whose rows may contain the ``STAR`` wildcard."""
        return self._table(items, allowed, wildcards=True)

    def _table(self, items, allowed, *, wildcards=False) -> ClauseGroup:
        items_list = list(items)
        for item in items_list:
            if not isinstance(item, (Literal, IntVar, EnumVar)):
                raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")
            if item._model is not self:
                raise ValueError("Table items must belong to this model.")

        norm_rows: list[tuple[object, ...]] = []
        seen: set[tuple[object, ...]] = set()
        width = len(items_list)
        for raw_row in allowed:
            try:
                row = tuple(raw_row)
            except TypeError as exc:
                raise TypeError("Table rows must be iterable.") from exc
            if len(row) != width:
                raise ValueError("Table rows must match vector length.")
            normalized: list[object] = []
            impossible = False
            for item, value in zip(items_list, row):
                normalized_value = STAR if wildcards and value is STAR else self._table_normalize_value(item, value)
                if normalized_value is _TABLE_IMPOSSIBLE:
                    impossible = True
                    break
                normalized.append(normalized_value)
            if impossible:
                continue
            norm_row = tuple(normalized)
            if norm_row in seen:
                continue
            seen.add(norm_row)
            norm_rows.append(norm_row)

        has_wildcards = wildcards and any(any(value is STAR for value in row) for row in norm_rows)
        if has_wildcards:
            if any(all(value is STAR for value in row) for row in norm_rows):
                norm_rows = [(STAR,) * width]
            else:
                from ._table import remove_subsumed_rows
                norm_rows = remove_subsumed_rows(norm_rows, STAR)
        elif width == 1 and isinstance(items_list[0], IntVar):
            return items_list[0]._allowed_values(cast(int, row[0]) for row in norm_rows)

        row_atoms = None

        def _get_row_atoms():
            nonlocal row_atoms
            if row_atoms is None:
                row_atoms = [
                    tuple(self._table_value_atom(item, value)
                          for item, value in zip(items_list, row) if value is not STAR)
                    for row in norm_rows
                ]
            return row_atoms

        def _build() -> ClauseGroup:
            if not norm_rows:
                return ClauseGroup(self, [Clause(self, [])])
            if width == 0:
                return ClauseGroup(self, [])
            row_atoms = _get_row_atoms()
            if has_wildcards:
                if len(row_atoms) == 1:
                    return ClauseGroup(self, [Clause(self, [atom]) for atom in row_atoms[0]])
                selectors = [self.fresh_internal_bool() for _ in row_atoms]
                clauses = [Clause(self, selectors)]
                clauses.extend(Clause(self, [~selector, atom])
                               for selector, atoms in zip(selectors, row_atoms) for atom in atoms)
                return ClauseGroup(self, clauses)
            if width == 1:
                return ClauseGroup(self, [Clause(self, [atoms[0] for atoms in row_atoms])])
            if width == 2:
                clauses: list[Clause] = []
                by_left: dict[object, tuple[Literal, list[Literal]]] = {}
                by_right: dict[object, tuple[Literal, list[Literal]]] = {}
                for normalized, atoms in zip(norm_rows, row_atoms):
                    left_value, right_value = normalized
                    left_atom, right_atom = atoms
                    left_entry = by_left.setdefault(left_value, (left_atom, []))
                    left_entry[1].append(right_atom)
                    right_entry = by_right.setdefault(right_value, (right_atom, []))
                    right_entry[1].append(left_atom)
                clauses.append(Clause(self, [entry[0] for entry in by_left.values()]))
                clauses.append(Clause(self, [entry[0] for entry in by_right.values()]))
                for left_atom, right_atoms in by_left.values():
                    if len(right_atoms) < len(by_right):
                        clauses.append(Clause(self, [~left_atom, *right_atoms]))
                for right_atom, left_atoms in by_right.values():
                    if len(left_atoms) < len(by_left):
                        clauses.append(Clause(self, [~right_atom, *left_atoms]))
                return ClauseGroup(self, clauses)
            if len(row_atoms) == 1:
                return ClauseGroup(self, [Clause(self, [atom]) for atom in row_atoms[0]])

            anchor = next((i for i in range(width)
                           if len({row[i] for row in norm_rows}) == len(norm_rows)), None)
            selectors = ([atoms[anchor] for atoms in row_atoms] if anchor is not None
                         else [self.bool() for _ in row_atoms])
            clauses = [Clause(self, selectors)]
            for selector, atoms in zip(selectors, row_atoms):
                clauses.extend(Clause(self, [~selector, atom])
                               for i, atom in enumerate(atoms) if i != anchor)
            return ClauseGroup(self, clauses)

        def _build_negative() -> ClauseGroup:
            return ClauseGroup(self, [
                Clause(self, [~atom for atom in atoms]) for atoms in _get_row_atoms()
            ])

        return _ReifiableClauseGroup(self, _build, _build_negative)

    def _as_clausegroup(self, constraint) -> ClauseGroup:
        if isinstance(constraint, bool):
            lit = self._get_bool_constant_literal(constraint)
            return ClauseGroup(self, [Clause(self, [lit])])
        if isinstance(constraint, PBConstraint):
            _ensure_model(self, constraint)
            return constraint.clauses()
        if isinstance(constraint, ClauseGroup):
            _ensure_model(self, constraint)
            return constraint
        if isinstance(constraint, Clause):
            _ensure_model(self, constraint)
            return ClauseGroup(self, [constraint])
        if isinstance(constraint, Literal):
            _ensure_model(self, constraint)
            return ClauseGroup(self, [Clause(self, [constraint])])
        raise TypeError("Expected Literal, Clause, or ClauseGroup")

    def _append_soft_entry(
        self,
        weight: int | float,
        clause: Clause | Sequence[int],
        group_id: Optional[int] = None,
        *,
        raw_weight: Optional[int | float] = None,
    ) -> int:
        if isinstance(clause, Clause):
            clause_dims = tuple(int(x) for x in clause.dimacs if int(x) != 0)
        else:
            clause_dims = tuple(int(x) for x in clause if int(x) != 0)
        idx = len(self._soft)
        self._soft.append((weight, clause_dims))
        sid = self._next_soft_id
        self._next_soft_id += 1
        self._soft_ids.append(sid)
        self._soft_id_to_index[sid] = idx
        self._soft_raw_weight_by_id[sid] = weight if raw_weight is None else raw_weight
        if group_id is not None:
            gid = int(group_id)
            self._soft_group_to_ids.setdefault(gid, []).append(sid)
            self._soft_id_to_group[sid] = gid
        return sid

    def _set_soft_weight_internal(
        self,
        sid: int,
        new_weight: int | float,
        *,
        allow_zero: bool = False,
        allow_when_sat: bool = False,
    ) -> None:
        sid = int(sid)
        if sid not in self._soft_id_to_index:
            raise KeyError(f"Unknown soft id {sid!r}")
        if isinstance(new_weight, bool) or not isinstance(new_weight, (int, float)) or not math.isfinite(new_weight):
            raise ValueError("Soft weight must be finite numeric.")
        if allow_zero:
            if new_weight < 0:
                raise ValueError("Soft weight must be non-negative.")
        else:
            if new_weight <= 0:
                raise ValueError("Soft weight must be positive.")
        idx = self._soft_id_to_index[sid]
        old_w, clause = self._soft[idx]
        if self._debug_level >= self.DEBUG_DELTA:
            self._debug(
                self.DEBUG_DELTA,
                f"update_soft sid={sid} old={int(old_w)} new={int(new_weight)} cl={self._clause_to_dimacs_list(clause)}",
            )
        self._inc_state.update_soft_weight(
            int(sid),
            new_weight,
            allow_zero=bool(allow_zero),
            allow_when_sat=bool(allow_when_sat),
        )
        self._soft[idx] = (new_weight, clause)

    def close_incremental(self) -> None:
        """Close any bound incremental backend for this model."""
        self._inc_state.close()

    def __iand__(self, constraint):
        _ensure_model(self, constraint)
        if isinstance(constraint, _ReifiableClauseGroup):
            parts = constraint._posting_parts()
            if parts is not None:
                for part in parts:
                    self.__iand__(part)
                return self
        hard0 = len(self._hard)
        soft0 = len(self._soft)
        scope_kind = "add_hard_pb" if isinstance(constraint, PBConstraint) else "add_hard"
        with self.profile_scope(scope_kind):
            inferred = None
            if isinstance(constraint, PBConstraint):
                constraint, inferred = self._prepare_pb_constraint(constraint, True, shared=True)
                if isinstance(constraint, _PendingPB):
                    self._defer_pb_constraint(constraint)
                    if inferred is not None:
                        group, exactly_one = inferred
                        self._register_amo_group(group, exactly_one=exactly_one)
                    if self._debug_level >= self.DEBUG_DELTA:
                        self._debug(self.DEBUG_DELTA, "defer_hard_pb count=1")
                    if self._auto_commit_pb:
                        self._commit_pb()
                    return self
            if isinstance(constraint, Literal):
                clauses = ((self._lit_to_dimacs(constraint),),)
            elif isinstance(constraint, Clause):
                clauses = (constraint.dimacs,)
            else:
                clauses = self._as_clausegroup(constraint)
                if isinstance(clauses, DeferredClauseGroup):
                    clauses = clauses._realize()
            self._ensure_deferred_defs_in_group(clauses)
            if isinstance(clauses, ClauseGroup):
                self._register_clausegroup_structure(clauses)
                clauses = clauses._enforcement_rows()
            self._hard.extend(clauses)
            if inferred is not None:
                group, exactly_one = inferred
                self._register_amo_group(group, exactly_one=exactly_one)
            if self._debug_level >= self.DEBUG_DELTA:
                self._debug(self.DEBUG_DELTA, f"add_hard count={len(clauses)}")
                if self._debug_level >= self.DEBUG_VERBOSE:
                    for i, c in enumerate(clauses):
                        self._debug(self.DEBUG_VERBOSE, f"  hard[{i}]={self._clause_to_dimacs_list(c)}")
            self._inc_state.route_deltas(hard0, soft0)
            return self

    def _add_soft(self, weight: int | float, constraint, *, dedup: bool = False, raw_weight: Optional[int | float] = None):
        validate_soft_constraint(self, constraint)
        hard0 = len(self._hard)
        soft0 = len(self._soft)
        group_id = self._next_soft_group_id
        self._next_soft_group_id += 1
        self._soft_group_to_ids[group_id] = []
        sids: list[int] = []

        def _done():
            if self._debug_level >= self.DEBUG_DELTA:
                hard_delta = len(self._hard) - hard0
                soft_delta = len(self._soft) - soft0
                self._debug(self.DEBUG_DELTA, f"add_soft hard_delta={hard_delta} soft_delta={soft_delta}")
                if self._debug_level >= self.DEBUG_VERBOSE:
                    for i, c in enumerate(self._hard[hard0:]):
                        self._debug(self.DEBUG_VERBOSE, f"  hard+[{i}]={self._clause_to_dimacs_list(c)}")
                    for i, (w, c) in enumerate(self._soft[soft0:]):
                        self._debug(
                            self.DEBUG_VERBOSE,
                            f"  soft+[{i}] w={int(w)} cl={self._clause_to_dimacs_list(c)}",
                        )
            self._inc_state.route_deltas(hard0, soft0)
            return sids

        def _soft_clause_signature(clause: Sequence[int]) -> tuple[int, ...]:
            return tuple(sorted(set(int(x) for x in clause)))

        def _find_soft_sid_for_clause(clause: Sequence[int]) -> int | None:
            sig = _soft_clause_signature(clause)
            for i, (_w, c) in enumerate(self._soft):
                if _soft_clause_signature(c) == sig:
                    return int(self._soft_ids[i])
            return None

        def _append_or_merge_soft(
            weight_i: int | float,
            clause_i: Sequence[int],
            group_id_i: Optional[int],
            raw_weight_i: Optional[int | float] = None,
        ) -> int:
            if not clause_i:
                clause_i = (self._lit_to_dimacs(self._get_bool_constant_literal(False)),)
            if not dedup:
                return self._append_soft_entry(weight_i, clause_i, group_id=group_id_i, raw_weight=raw_weight_i)
            sid_existing = _find_soft_sid_for_clause(clause_i)
            if sid_existing is None:
                return self._append_soft_entry(weight_i, clause_i, group_id=group_id_i, raw_weight=raw_weight_i)
            # Accumulate onto existing soft clause.
            idx_existing = self._soft_id_to_index[sid_existing]
            old_w, _old_clause = self._soft[idx_existing]
            old_raw = self._soft_raw_weight_by_id.get(int(sid_existing), old_w) if old_w > 0 else 0
            if weight_i:
                self._set_soft_weight_internal(
                    sid_existing,
                    old_w + weight_i,
                    allow_zero=False,
                    allow_when_sat=True,
                )
            self._soft_raw_weight_by_id[int(sid_existing)] = old_raw + (weight_i if raw_weight_i is None else raw_weight_i)
            # Keep per-group membership for SoftRef handles.
            if group_id_i is not None:
                gid = int(group_id_i)
                ids = self._soft_group_to_ids.setdefault(gid, [])
                if sid_existing not in ids:
                    ids.append(sid_existing)
            return sid_existing

        def _add_soft_group_targeted(group: ClauseGroup) -> None:
            if group.is_empty():
                return
            c0 = group.single_clause_or_none()
            if c0 is not None:
                self._ensure_deferred_defs_in_group(group)
                sid = _append_or_merge_soft(weight, c0, group_id, raw_weight)
                sids.append(sid)
                return
            # One weighted penalty + gated hard network (targeted relaxation).
            r = self.bool()  # hidden relaxation literal (anonymous)
            sid = _append_or_merge_soft(weight, (self._lit_to_dimacs(~r),), group_id, raw_weight)
            sids.append(sid)
            gated = group.only_if(~r)
            self._ensure_deferred_defs_in_group(gated)
            self._hard.extend(gated._enforcement_rows())

        # Targeted relaxation for multi-clause structures (including PBConstraint):
        # add one weighted penalty literal and gate the internal network hard.
        if isinstance(constraint, PBConstraint):
            prepared, _ = self._prepare_pb_constraint(constraint)
            if isinstance(prepared, ClauseGroup):
                _add_soft_group_targeted(prepared)
                return group_id, _done()
            r = self.bool()  # hidden relaxation literal (anonymous)
            sid = _append_or_merge_soft(weight, (self._lit_to_dimacs(~r),), group_id, raw_weight)
            sids.append(sid)
            self._defer_pb_constraint(prepared.only_if(~r))
            if self._auto_commit_pb:
                self._commit_pb(route=False)
            return group_id, _done()

        if isinstance(constraint, ClauseGroup):
            _ensure_model(self, constraint)
            _add_soft_group_targeted(constraint)
            return group_id, _done()

        group = self._as_clausegroup(constraint)
        self._ensure_deferred_defs_in_group(group)
        for c in group._enforcement_rows():
            sid = _append_or_merge_soft(weight, c, group_id, raw_weight)
            sids.append(sid)
        return group_id, _done()

    def add_soft(self, constraint, weight: int):
        """Deprecated: use a numeric penalty in ``model.obj`` instead."""
        warnings.warn("add_soft() is deprecated; use obj.add(~literal, weight=w), "
                      "or reify a compound condition first.", FutureWarning, stacklevel=2)
        return self.obj._add_preference(constraint, weight)

    def update_soft_weight(self, target, new_weight: int | float) -> None:
        """Deprecated: use obj.update(ref, weight=new_weight)."""
        warnings.warn("update_soft_weight() is deprecated; use obj.update(ref, weight=new_weight).",
                      FutureWarning, stacklevel=2)
        self._coerce_soft_weight(new_weight, allow_zero=False)
        self.obj._reweight_soft(target, new_weight)

    def _try_reify_cardinality(self, constraint: PBConstraint, indicator: Literal):
        # Use the same semantic plan for reification before any lowering.
        plan = plan_comparison(self, constraint._lhs, constraint._op, constraint._rhs)
        if plan is not None:
            return plan.reify(self, indicator, constraint._conditions)
        if semantic_affine_pair(constraint._lhs, constraint._rhs) is not None:
            return None  # Full order ladders cannot be a Boolean-only count.
        lhs, rhs, op = constraint._lhs, constraint._rhs, constraint._op
        normalized = None
        if not (lhs.int_terms or rhs.int_terms) and op in ("<=", "<", ">=", ">", "=="):
            self._validate_integral_pbexpr(lhs)
            self._validate_integral_pbexpr(rhs)
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        shared = _EncoderDispatch._try_reify_cardinality(self, constraint, indicator, normalized=normalized)
        if shared is not None:
            return shared
        return _EncoderDispatch._try_reify_weighted(self, constraint, indicator, normalized=normalized)

    def _compile_pb_compare(self, lhs: PBExpr, op: str, rhs: PBExpr, *, conditions=()) -> ClauseGroup:
        with self.profile_scope("compile_pb_compare", metadata={"op": op}):
            _ensure_model(self, lhs, rhs)
            semantic = plan_comparison(self, lhs, op, rhs)
            if semantic is not None:
                return CompiledConstraint.guard(semantic.emit(self), conditions)
            direct = self._compile_semantic_affine(lhs, op, rhs, conditions=conditions)
            if direct is not None:
                return direct
            return self._compile_lowered_pb(
                self._lower_hard_pb(lhs), op, self._lower_hard_pb(rhs), conditions=conditions,
            )

    def _compile_semantic_affine(self, lhs, op, rhs, *, posting=False, affine=None, shared=False, conditions=()):
        if op == "!=" or self._debug_level >= self.DEBUG_COMPILE:
            # Preserve the detailed literal-level diagnostic output.
            return None
        if affine is None:
            affine = semantic_affine_pair(lhs, rhs)
        if affine is None:
            return None
        self._validate_integral_pbexpr(lhs)
        self._validate_integral_pbexpr(rhs)
        if posting:
            specialized = _EncoderDispatch.try_specialized(self, lhs, op, rhs, shared=shared)
            if specialized is not None:
                return CompiledConstraint.guard(specialized, conditions)
        key = _affine_pb_cache_key(affine, op)
        cached = self._pb_clause_cache.get(key)
        if cached is not None:
            return cached.materialize(conditions)
        if not posting:
            specialized = _EncoderDispatch.try_specialized(self, lhs, op, rhs)
            if specialized is not None:
                compiled = CompiledConstraint.from_group(specialized)
                self._pb_clause_cache[key] = compiled
                return compiled.materialize(conditions)
        # The same count-based affine normal form as legacy extraction.
        counts = affine.count_sum(self)
        group = _EncoderDispatch.compile_affine_sum(self, counts, op)
        if group is not None:
            compiled = CompiledConstraint.from_group(group)
            self._pb_clause_cache[key] = compiled
            return compiled.materialize(conditions)
        return None

    def _debug_normalized_comparison(self, op, normalized, lits=None):
        if self._debug_level >= self.DEBUG_COMPILE:
            if lits is None:
                lits = [self._lit_to_dimacs(lit) for lit in normalized.literals]
            terms = ", ".join(f"{w}*{l}" for w, l in zip(normalized.weights, lits))
            self._debug(self.DEBUG_COMPILE, f"pb_normalize raw_op={op} -> op={normalized.comparator} bound={normalized.bound} terms=[{terms}]")

    def _compile_lowered_pb(self, lhs, op, rhs, *, normalized=None, specialized_checked=False, conditions=()):
        if op == "!=":
            sel = self.bool()
            g_lt = self._compile_lowered_pb(lhs, "<", rhs).only_if(sel)
            g_gt = self._compile_lowered_pb(lhs, ">", rhs).only_if(~sel)
            return CompiledConstraint.guard(g_lt & g_gt, conditions)
        if normalized is None:
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        lits = [self._lit_to_dimacs(lit) for lit in normalized.literals]
        self._debug_normalized_comparison(op, normalized, lits)
        key = _canonical_pb_cache_key(normalized.comparator, normalized.bound, lits, normalized.weights)
        cached = self._pb_clause_cache.get(key)
        if cached is not None:
            self._debug(self.DEBUG_COMPILE, "pb_cache hit")
            return cached.materialize(conditions)
        self._debug(self.DEBUG_COMPILE, "pb_cache miss")
        compiled = _EncoderDispatch.compile_template(self, lhs, op, rhs, normalized=normalized,
                                                     specialized_checked=specialized_checked)
        self._pb_clause_cache[key] = compiled
        return compiled.materialize(conditions)

    def _defer_pb_constraint(self, constraint: _PendingPB) -> None:
        """Queue an already normalized comparison; facts and policy remain live."""
        current = self._encoding_profile.current_event() if self._encoding_profile is not None else None
        self._pending_pb_constraints.append(
            _DeferredPBEntry(
                constraint=constraint,
                origin_event_id=None if current is None else current.event_id,
                origin_kind=None if current is None else current.kind,
                origin_label=None if current is None else current.label,
            )
        )

    @property
    def _known_amo_groups(self):
        return self._structure_facts.amo.groups

    @property
    def _known_eo_groups(self):
        return self._structure_facts.eo.groups

    def _register_amo_group(self, lits: Sequence[int], *, exactly_one: bool = False) -> None:
        self._structure_facts.register(lits, exactly_one=exactly_one)

    def _register_small_int_eq_family_from_lits(self, lits: Sequence[Literal], *, max_span: int = 8) -> list[list[int]]:
        present: dict[int, tuple[IntVar, set[int]]] = {}
        for lit in lits:
            owner = self._intvar_eq_owner_by_litid.get(int(self._lit_to_dimacs(lit)))
            if owner is None:
                continue
            iv, value = owner
            key = id(iv)
            if key not in present:
                present[key] = (iv, set())
            present[key][1].add(int(value))

        added_groups: list[list[int]] = []
        for iv, seen_values in present.values():
            span = int(iv._span())
            if span <= 1 or span > int(max_span) or len(seen_values) < 2:
                continue
            group = [int(self._lit_to_dimacs(iv == value)) for value in range(int(iv.lb), int(iv.ub) + 1)]
            self._register_amo_group(group, exactly_one=True)
            added_groups.append(group)
        return added_groups

    def _infer_amo_fact(self, lits, comparator, reduced, *, has_integer_terms=False):
        if comparator not in {"<=", "=="} or reduced.truth is False or reduced.bound != 1:
            return None
        group = []
        all_groupable = not has_integer_terms
        for lit in lits:
            dim = self._lit_to_dimacs(lit)
            if lit.id not in self._intvar_threshold_owner_by_litid and dim not in self._intvar_eq_owner_by_litid:
                group.append(dim)
            else:
                all_groupable = False
        if len(group) <= 1:
            return None
        return group, comparator == "==" and all_groupable

    def _infer_pb_cardinality_structure(self, constraint, normalized):
        if constraint._conditions or constraint._op not in {"<=", "<", "=="}:
            return None
        return self._infer_amo_fact(normalized.literals, normalized.comparator, normalized.reduced)

    def _infer_semantic_amo_fact(self, constraint, affine):
        if constraint._conditions or constraint._op not in {"<=", "<", "=="}:
            return None
        if len(affine.booleans) < 2:
            return None
        comparator, bound, ranges, booleans = _affine_pb_normalization(affine, constraint._op)
        reduced = reduce_positive_bound(
            [w for _,_,w in ranges] + [w for w,_ in booleans], comparator, bound,
            multiplicities=[last-first+1 for first,last,_ in ranges] + [1]*len(booleans),
        )
        return self._infer_amo_fact(
            (lit for _,lit in booleans), comparator, reduced, has_integer_terms=True,
        )

    def _prepare_pb_constraint(self, constraint: PBConstraint, infer_facts=False, *, shared=False):
        """One posting boundary: semantic plan, lowered eager route, or normalized pending item."""
        with self.profile_scope("prepare_pb_constraint", metadata={"op": constraint._op}):
            _ensure_model(self, constraint)
            lhs, op, rhs = constraint._lhs, constraint._op, constraint._rhs

            def gated(group):
                return CompiledConstraint.guard(group, constraint._conditions)

            semantic = plan_comparison(self, lhs, op, rhs)
            if semantic is not None:
                return gated(semantic.emit(self)), None

            affine = semantic_affine_pair(lhs, rhs) if lhs.int_terms or rhs.int_terms else None
            if affine is not None:
                direct = self._compile_semantic_affine(lhs, op, rhs, posting=True, affine=affine, shared=shared, conditions=constraint._conditions)
                if direct is not None:
                    inferred = self._infer_semantic_amo_fact(constraint, affine) if infer_facts else None
                    return direct, inferred

            lazy = any(isinstance(item, _LazyIntExpr) for expr in (lhs, rhs) for _, item in expr.int_terms)
            lhs_r, rhs_r = self._lower_hard_pb(lhs), self._lower_hard_pb(rhs)
            normalized = None
            if infer_facts and not constraint._conditions and op in {"<=", "<", "=="}:
                normalized = _EncoderDispatch.normalize_comparison(lhs_r, op, rhs_r)
                inferred = self._infer_pb_cardinality_structure(constraint, normalized)
            else:
                inferred = None
            if lazy and constraint._compiled is not None:
                return constraint._compiled._copy(), inferred

            def compile_eager(checked=False):
                with self.profile_scope("compile_pb_compare", metadata={"op": op}):
                    group = self._compile_lowered_pb(lhs_r, op, rhs_r, normalized=normalized,
                                                     specialized_checked=checked, conditions=constraint._conditions)
                if lazy:
                    constraint._compiled = group._copy()
                return group, inferred

            if lazy or uses_binary_integer(self, lhs_r, rhs_r):
                return compile_eager()
            eager = _EncoderDispatch.try_specialized(self, lhs_r, op, rhs_r, normalized=normalized, shared=shared)
            if eager is not None:
                return gated(eager), inferred
            if op == "!=":
                return compile_eager()

            def uses_ladder(expr):
                return any(
                    term.literal.id in self._intvar_threshold_owner_by_litid
                    and self._lit_to_dimacs(term.literal) not in self._intvar_eq_owner_by_litid
                    for term in expr.terms
                )
            if uses_ladder(lhs_r) or uses_ladder(rhs_r):
                return compile_eager(checked=True)
            if normalized is None:
                normalized = _EncoderDispatch.normalize_comparison(lhs_r, op, rhs_r)
            self._debug_normalized_comparison(op, normalized)
            if normalized.reduced.truth is not None:
                return compile_eager(checked=True)
            # A pending unit AMO/EO emits its own clauses independently of
            # structural facts. A weighted comparison might instead consume
            # its inferred AMO/EO and omit those clauses. Establish its CNF
            # before publishing the fact, so the encoder cannot use itself
            # as a premise.
            if inferred is not None and not all(w == 1 for w in normalized.weights):
                return compile_eager(checked=True)
            return _PendingPB(normalized, constraint._conditions), inferred

    def _commit_pb(self, *, route: bool = True) -> None:
        """Materialize all deferred PB/Card constraints into hard clauses.

        Idempotent: once pending constraints are flushed, repeated calls are
        no-ops until new PB/Card constraints are added to the model.
        """
        if not self._pending_pb_constraints:
            return
        with self.profile_scope("commit_pb", metadata={"route": bool(route)}):
            hard0 = len(self._hard)
            soft0 = len(self._soft)
            pending, self._pending_pb_constraints = self._pending_pb_constraints, []

            batch_entries: list[tuple[_DeferredPBEntry, PBItem]] = []
            staged_groups: list[ClauseGroup] = []

            def _rollback() -> None:
                # Deferred compilation must be all-or-nothing: callers can
                # retry after an encoder failure without inheriting clauses
                # from an earlier item in the same flush.
                del self._hard[hard0:]
                self._pending_pb_constraints = pending

            def _register_post_compile(item: PBItem, *, allow: bool) -> None:
                if not allow:
                    return
                if item.is_cardinality and item.bound == 1:
                    if item.cmp_op == "<=":
                        self._register_amo_group(item.lits, exactly_one=False)
                    elif item.cmp_op == "==":
                        self._register_amo_group(item.lits, exactly_one=True)

            def _stage_group(group: ClauseGroup) -> None:
                self._hard.extend(group._enforcement_rows())
                staged_groups.append(group)

            def _compile_single(item: PBItem) -> CompiledConstraint:
                if self._debug_level >= self.DEBUG_COMPILE:
                    if item.is_cardinality:
                        self._debug(
                            self.DEBUG_COMPILE,
                            f"encode path=structured_card_auto op={item.cmp_op} bound={int(item.bound)} n={len(item.lits)}",
                        )
                    else:
                        self._debug(
                            self.DEBUG_COMPILE,
                            f"encode path=structured_pb_auto op={item.cmp_op} bound={int(item.bound)} n={len(item.lits)} weights_sum={sum(item.get_weights())}",
                        )
                try:
                    cnf = PBCompiler._compile_prepared(
                        item.lits, item.get_weights(), item.bound, item.cmp_op,
                        self._structure_facts, self._top_id(), track_enforcement=True,
                    )
                    return self._compiled_pb_from_encoding(cnf)
                except Exception:
                    _rollback()
                    raise

            prepared_entries: list[tuple[int, _DeferredPBEntry, PBItem, tuple[str, int, tuple[tuple[int, int], ...]], bool]] = []
            for idx, entry in enumerate(pending):
                literals, weights, comparator, bound = entry.constraint.comparison.for_batch()
                lits = [self._lit_to_dimacs(lit) for lit in literals]
                self._register_small_int_eq_family_from_lits(literals)
                pb_item = PBItem(
                    lits=lits, weights=list(weights) if not all(w == 1 for w in weights) else None,
                    bound=bound, cmp_op=comparator,
                )
                cache_key = _canonical_pb_cache_key(pb_item.cmp_op, pb_item.bound, lits, weights)
                prepared_entries.append((idx, entry, pb_item, cache_key, bool(entry.constraint.conditions)))

            def _priority(item: PBItem) -> tuple[int, int]:
                is_card = item.is_cardinality
                is_amo_eo = is_card and int(item.bound) == 1 and str(item.cmp_op) in {"<=", "=="}
                if is_amo_eo:
                    return (0, 0)
                if is_card:
                    return (1, 0)
                return (2, 0)

            prepared_entries.sort(key=lambda row: (_priority(row[2]), row[0]))

            for _idx, entry, pb_item, cache_key, has_conditions in prepared_entries:
                metadata = {
                    "origin_event_id": entry.origin_event_id,
                    "origin_kind": entry.origin_kind,
                    "origin_label": entry.origin_label,
                }
                with self.profile_scope("commit_pb_constraint", metadata=metadata):
                    cached = self._pb_clause_cache.get(cache_key)
                    if cached is not None:
                        if self._debug_level >= self.DEBUG_COMPILE:
                            self._debug(self.DEBUG_COMPILE, "pb_cache hit")
                        _stage_group(cached.materialize(entry.constraint.conditions))
                        _register_post_compile(pb_item, allow=not has_conditions)
                        continue
                    if self._debug_level >= self.DEBUG_COMPILE:
                        self._debug(self.DEBUG_COMPILE, "pb_cache miss")

                    if has_conditions:
                        compiled = _compile_single(pb_item)
                        self._pb_clause_cache[cache_key] = compiled
                        _stage_group(compiled.materialize(entry.constraint.conditions))
                        _register_post_compile(pb_item, allow=False)
                        continue

                    can_batch_merge = (
                        bool(self._merge_pb_optimization_enabled)
                        and not pb_item.is_cardinality
                        and pb_item.cmp_op == "<="
                        and len(pb_item.lits) > 2
                    )
                    if can_batch_merge:
                        batch_entries.append((entry, pb_item))
                        continue

                    compiled = _compile_single(pb_item)
                    self._pb_clause_cache[cache_key] = compiled
                    _stage_group(compiled.materialize())
                    _register_post_compile(pb_item, allow=True)

            if batch_entries:
                try:
                    cnfs = PBCompiler.compile_batch_with_options(
                        items=[item for _entry, item in batch_entries],
                        amo_groups=self._structure_facts.amo,
                        eo_groups=self._structure_facts.eo,
                        top_id=self._top_id(),
                        merge_pb_optimization=bool(self._merge_pb_optimization_enabled),
                        kmerge_config=self._kmerge_config,
                    )
                    for cnf in cnfs:
                        _stage_group(self._cnfplus_to_clausegroup(cnf))
                except Exception:
                    _rollback()
                    raise
                for _entry, item in batch_entries:
                    _register_post_compile(item, allow=True)

            # Posting definitions updates their realization state. Wait until
            # compilation and conversion succeed before updating that state.
            for group in staged_groups:
                self._ensure_deferred_defs_in_group(group)

            if self._debug_level >= self.DEBUG_DELTA:
                self._debug(
                    self.DEBUG_DELTA,
                    f"commit_pb count={len(pending)} hard_delta={len(self._hard) - hard0}",
                )
            if route:
                self._inc_state.route_deltas(hard0, soft0)

    def _prepare_encoding(self, *, route: bool = True) -> None:
        self._commit_pb(route=route)
        self._ensure_all_pending_literal_defs_realized()

    def compile(self, *, assumptions: Optional[Sequence[object]] = None) -> None:
        """Finish pending constraint compilation without binding or loading a solver.

        Call after posting all constraints to preserve batching opportunities.
        Existing eager compilation and routing are unaffected. Repeated calls
        are no-ops until the model changes. Assumptions only reserve variable
        IDs; they are not posted and must be passed again to solve().
        """
        self._assert_lex_exclusive_usage()
        self._coerce_assumptions(assumptions)
        self._prepare_encoding(route=False)

    def prepare(
        self, *, backend: str = "auto", sat_solver_name: Optional[str] = None,
        maxsat_backend: Optional[str] = None, solver=None,
        solver_kwargs: Optional[dict] = None,
        assumptions: Optional[Sequence[object]] = None,
        sat_upgrade: str = "upgrade",
    ) -> None:
        """Compile and load the current formula into a bound solver, without search.

        Explicit solver or maxsat_backend selects MaxSAT in auto mode.
        Reuse an existing binding unless a SAT-to-MaxSAT upgrade is needed.
        Close it with close_incremental() before selecting a different solver.
        When supplying a solver for a new MaxSAT binding, pass a fresh instance
        or a factory that creates a fresh instance on each call.
        Assumptions reserve IDs only; supply them again to solve(). Replay
        backends may construct their underlying engine during solve().
        Tiered objectives currently do not support prepare().
        """
        self._assert_lex_exclusive_usage()
        if self._tier_obj_proxy.is_active():
            raise NotImplementedError("prepare() does not support tiered objectives.")
        if maxsat_backend is not None:
            if solver is not None:
                raise ValueError("Specify solver or maxsat_backend, not both.")
            solver = _resolve_maxsat_backend(maxsat_backend) or DefaultMaxSATSolver
        self._inc_state.prepare(
            sat_solver_name=sat_solver_name, backend=backend, solver=solver,
            solver_kwargs=solver_kwargs, sat_upgrade=sat_upgrade,
            explicit=True, assumptions=assumptions,
        )

    def to_cnf(self) -> CNF:
        """Export the current hard constraints to a native Hermax CNF.

        Raises:
            ValueError: If the model contains active soft clauses or tier objectives.
        """
        if self._tier_obj_proxy.is_active():
            raise ValueError("Model contains tier objectives; use to_wcnf() instead.")
        if any(weight > 0 for weight, _ in self._soft):
            raise ValueError("Model contains soft clauses; use to_wcnf() instead.")
        self._prepare_encoding()
        cnf = _hard_to_cnf(self._hard)
        cnf.nv = max(cnf.nv, self._top_id())
        return cnf

    def to_wcnf(self) -> WCNF:
        """Export a one-shot weighted formula, stratifying tier objectives.

        Weights are in the internal integer precision units. Additive objective
        offsets are not represented in WCNF; they do not affect its minimizers.
        """
        self._assert_lex_exclusive_usage()
        self._prepare_encoding()
        if self._tier_obj_proxy.is_active():
            formula, _ = self._stratified_wcnf(self._tier_obj_proxy.iter_active_tiers())
            return formula
        return self._flat_wcnf()

    def _soft_weight_gcd(self) -> int:
        if not bool(self._soft_gcd_opt_enabled):
            return 1
        g = 0
        for weight, _ in self._soft:
            if weight <= 0:
                continue
            if isinstance(weight, float):
                return 1
            g = math.gcd(g, weight)
            if g == 1:
                return 1
        return g or 1

    def _to_wcnf_for_solver(self) -> tuple[WCNF, int]:
        """Build solver WCNF plus soft-weight scaling factor for one-shot solve."""
        self._prepare_encoding()
        g = int(self._soft_weight_gcd())
        return self._flat_wcnf(divisor=g), g

    def _flat_wcnf(self, *, divisor: int = 1) -> WCNF:
        """Compile additive soft entries into unique weighted clauses.

        IPAMIR backends replace repeated soft-unit weights, so compilation
        must merge duplicates even when internal storage dedup is disabled.
        """
        wcnf = _hard_to_wcnf(self._hard)
        merged_soft: dict[tuple[int, ...], int | float] = {}
        for weight, clause in self._soft:
            if weight <= 0:
                continue
            ww = weight // divisor if divisor > 1 else weight
            signature = tuple(sorted(set(self._clause_to_dimacs_list(clause))))
            merged_soft[signature] = merged_soft.get(signature, 0) + ww
        for clause, weight in merged_soft.items():
            wcnf.append(list(clause), weight=weight)
        wcnf.nv = max(wcnf.nv, self._top_id())
        return wcnf

    def decode_model(self, model_lits: Sequence[int]) -> AssignmentView:
        """Return a decoded assignment view for a raw solver model."""
        return AssignmentView(self, model_lits)

    def _tier_entry_to_pbexpr(self, lit_weights: dict[int, int | float], offset: int) -> PBExpr:
        terms: list[Term] = []
        for dim, w in lit_weights.items():
            if w <= 0:
                continue
            clause_lit = self._dimacs_to_lit(int(dim))
            # Soft unit clause [clause_lit] contributes when violated:
            # weight * (~clause_lit)
            terms.append(Term(w, ~clause_lit))
        return PBExpr(self, terms, offset)

    def _tier_entry_to_clausegroup_units(self, lit_weights: dict[int, int | float]) -> ClauseGroup:
        clauses: list[Clause] = []
        for dim, w in lit_weights.items():
            if w <= 0:
                continue
            lit = self._dimacs_to_lit(int(dim))
            clauses.append(Clause(self, [lit]))
        return ClauseGroup(self, clauses)

    def _tier_hardening_group(self, lit_weights: dict[int, int | float], offset: int | float, bound_scaled: int | float) -> ClauseGroup:
        rhs = bound_scaled - offset
        active = {int(d): w for d, w in lit_weights.items() if w > 0}
        if not active:
            if rhs >= 0:
                return ClauseGroup(self, [])
            return ClauseGroup(self, [Clause(self, [])])
        if len(active) == 1:
            (dim, w), = active.items()
            if rhs < 0:
                return ClauseGroup(self, [Clause(self, [])])
            if rhs >= w:
                return ClauseGroup(self, [])
            lit = self._dimacs_to_lit(int(dim))
            return ClauseGroup(self, [Clause(self, [lit])])
        if any(isinstance(w, float) for w in active.values()):
            raise ValueError("Native float weights are not supported by lexicographic PB hardening.")
        tier_expr = self._tier_entry_to_pbexpr(active, int(offset))
        return self._compile_pb_compare(tier_expr, "<=", PBExpr(self, [], int(bound_scaled)))

    @staticmethod
    def _i64_max() -> int:
        return (1 << 63) - 1

    def _assert_lex_exclusive_usage(self) -> None:
        if self._tier_obj_proxy.is_active() and self._has_active_flat_objective():
            raise ValueError("model.obj/add_soft and model.tier_obj cannot be active simultaneously.")

    def _solve_lex_incremental(
        self,
        *,
        assumptions: Optional[Sequence[object]],
        solver,
        solver_kwargs: dict,
        raise_on_abnormal: bool,
    ) -> SolveResult:
        tiers = self._tier_obj_proxy.iter_active_tiers()
        assumptions_dimacs = self._coerce_assumptions(assumptions)
        tier_costs: list[int | float] = []
        tier_models: list[list[int]] = []
        hardening: list[ClauseGroup] = []
        last_status = "unknown"
        last_raw_model: list[int] | None = None
        last_backend = "hermax.unknown"

        for stage, (_tier_idx, lit_weights, offset) in enumerate(tiers):
            # Build temporary one-shot formula from hard + hardening + current tier soft units.
            self._ensure_deferred_defs_in_group(ClauseGroup._from_dimacs_trusted(self, self._hard))
            soft_group = self._tier_entry_to_clausegroup_units(lit_weights)
            self._ensure_deferred_defs_in_group(soft_group)

            formula = _hard_to_wcnf(self._hard)
            for a in assumptions_dimacs:
                v = abs(int(a))
                if v > 0:
                    formula.append([int(v), -int(v)])
            for g in hardening:
                for c in g._enforcement_rows():
                    formula.append(self._clause_to_dimacs_list(c))
            for dim, w in lit_weights.items():
                if w > 0:
                    formula.append([int(dim)], weight=w)

            res = self._solve_with_hermax_solver(
                solver=solver if solver is not None else DefaultMaxSATSolver,
                solver_kwargs=solver_kwargs,
                assumptions=assumptions_dimacs,
                raise_on_abnormal=raise_on_abnormal,
                formula_override=formula,
                objective_constant_override=offset,
            )
            last_status = res.status
            last_backend = res.backend
            last_raw_model = list(res.raw_model) if res.raw_model is not None else None
            if not res.ok:
                return SolveResult(
                    self,
                    status=res.status,
                    raw_model=res.raw_model,
                    cost=None,
                    backend=res.backend,
                    tier_costs=None,
                    tier_models=None,
                )
            # An interrupted incumbent is feasible, but it is not an optimum.
            # Advancing would incorrectly harden the tier at its incumbent cost.
            if res.status == "interrupted_sat":
                return SolveResult(
                    self,
                    status=res.status,
                    raw_model=res.raw_model,
                    cost=res.cost,
                    backend=res.backend,
                    tier_costs=None,
                    tier_models=None,
                )
            assert res.cost is not None
            tier_costs.append(res.cost)
            tier_models.append(list(res.raw_model or []))

            if stage == len(tiers) - 1:
                break

            # Harden current tier optimum for next tiers: tier_expr <= tier_cost_scaled
            hard_bound_scaled = self._tier_obj_proxy._scaled_cost(
                lit_weights, offset, res.assignment
            )
            hard_group = self._tier_hardening_group(lit_weights, offset, hard_bound_scaled)
            self._ensure_deferred_defs_in_group(hard_group)
            hardening.append(hard_group)

        final_cost = tier_costs[-1] if tier_costs else None
        return SolveResult(
            self,
            status=last_status,
            raw_model=last_raw_model,
            cost=final_cost,
            backend=last_backend,
            tier_costs=tier_costs or None,
            tier_models=tier_models or None,
        )

    def _stratified_wcnf(self, tiers) -> tuple[WCNF, int | float]:
        """Compile a lexicographic objective for a single weighted solve."""
        if self._objective_precision_decimals is None and any(
            isinstance(weight, float)
            for _tier_idx, weights, _offset in tiers
            for weight in weights.values()
        ):
            raise ValueError(
                "Lexicographic stratification requires integer weights; "
                "use lex_strategy='incremental' with a float-capable solver."
            )

        max_var: list[int] = []
        for _idx, lit_weights, offset in tiers:
            capacity = sum((w for w in lit_weights.values() if w > 0), 0)
            if capacity > self._i64_max() or (isinstance(capacity, float) and not math.isfinite(capacity)):
                raise OverflowError("Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'.")
            max_var.append(int(math.ceil(capacity)))

        bases = [1] * len(tiers)
        i64 = self._i64_max()
        for i in range(len(tiers) - 2, -1, -1):
            factor = int(max_var[i + 1]) + 1
            if factor <= 0:
                factor = 1
            if bases[i + 1] > 0 and bases[i + 1] > i64 // factor:
                raise OverflowError("Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'.")
            bases[i] = int(bases[i + 1]) * int(factor)
            if bases[i] > i64:
                raise OverflowError("Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'.")

        flat_lit_weights: dict[int, int | float] = {}
        flat_offset = 0
        for i, (_idx, lit_weights, offset) in enumerate(tiers):
            b = int(bases[i])
            flat_offset += offset * b
            if abs(flat_offset) > i64 or (isinstance(flat_offset, float) and not math.isfinite(flat_offset)):
                raise OverflowError("Lexicographic stratification offset overflow risk detected. Use lex_strategy='incremental'.")
            for dim, w in lit_weights.items():
                ww = w * b
                if ww <= 0:
                    continue
                if ww > i64 or (isinstance(ww, float) and not math.isfinite(ww)):
                    raise OverflowError("Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'.")
                flat_lit_weights[int(dim)] = flat_lit_weights.get(int(dim), 0) + ww
                combined = flat_lit_weights[int(dim)]
                if combined > i64 or (isinstance(combined, float) and not math.isfinite(combined)):
                    raise OverflowError("Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'.")

        self._ensure_deferred_defs_in_group(ClauseGroup._from_dimacs_trusted(self, self._hard))
        soft_group = self._tier_entry_to_clausegroup_units(flat_lit_weights)
        self._ensure_deferred_defs_in_group(soft_group)

        formula = _hard_to_wcnf(self._hard)
        for dim, w in flat_lit_weights.items():
            if w > 0:
                formula.append([int(dim)], weight=w)

        formula.nv = max(formula.nv, self._top_id())
        return formula, flat_offset

    def _solve_lex_stratified(
        self,
        *,
        assumptions: Optional[Sequence[object]],
        solver,
        solver_kwargs: dict,
        raise_on_abnormal: bool,
    ) -> SolveResult:
        tiers = self._tier_obj_proxy.iter_active_tiers()
        assumptions_dimacs = self._coerce_assumptions(assumptions)
        if not tiers:
            return self.solve(
                assumptions=assumptions_dimacs,
                incremental=False,
                solver=solver,
                solver_kwargs=solver_kwargs,
                raise_on_abnormal=raise_on_abnormal,
            )

        formula, flat_offset = self._stratified_wcnf(tiers)

        res = self._solve_with_hermax_solver(
            solver=solver if solver is not None else DefaultMaxSATSolver,
            solver_kwargs=solver_kwargs,
            assumptions=assumptions_dimacs,
            raise_on_abnormal=raise_on_abnormal,
            formula_override=formula,
            objective_constant_override=flat_offset,
        )
        if not res.ok:
            return SolveResult(
                self,
                status=res.status,
                raw_model=res.raw_model,
                cost=res.cost,
                backend=res.backend,
                tier_costs=None,
                tier_models=None,
            )

        tier_costs: list[int | float] = []
        for _idx, lit_weights, offset in tiers:
            scaled = self._tier_obj_proxy._scaled_cost(lit_weights, offset, res.assignment)
            tier_costs.append(self._format_objective_cost(scaled))

        return SolveResult(
            self,
            status=res.status,
            raw_model=res.raw_model,
            cost=res.cost,
            backend=res.backend,
            tier_costs=tier_costs,
            tier_models=None,
        )

    def solve(
        self,
        *,
        sat_solver_name: str = "g4",
        maxsat_backend: str = "coretrail",
        solver=None,
        solver_kwargs: Optional[dict] = None,
        assumptions: Optional[Sequence[object]] = None,
        incremental: bool = True,
        backend: str = "auto",
        raise_on_abnormal: bool = False,
        sat_upgrade: str = "upgrade",
        lex_strategy: Optional[str] = None,
        time_limit: Optional[float] = None,
    ) -> SolveResult:
        """Solve the model using the selected backend.

        By default, hard-only models use PySAT and models with soft clauses use
        CoreTrail. Pass ``solver`` to select another Hermax IPAMIR solver.
        Whenever the model loads a formula into a supplied solver, the caller
        must pass a fresh instance or a factory that creates a fresh instance
        on each call. A live incremental binding reuses its solver.

        Notes:
            Assumptions accept integer DIMACS literals, :class:`Literal`, or
            unit :class:`Term` values. Plain ``bool`` values are rejected.
            In incremental mode, adding soft clauses can switch a SAT binding
            to MaxSAT when ``sat_upgrade`` allows it.
            ``lex_strategy`` applies only to tiered objectives.
            Sequential tiered solving requires a solver class or factory.
        """
        limit = validate_time_limit(time_limit)
        if not isinstance(incremental, bool):
            raise TypeError("incremental must be a bool.")
        self._assert_lex_exclusive_usage()
        ls = None if lex_strategy is None else str(lex_strategy).lower()
        if ls is not None and ls not in {"incremental", "stratified"}:
            raise ValueError("lex_strategy must be one of: incremental, stratified")

        # Reserve assumptions before any route compiles pending constraints.
        assumptions = self._coerce_assumptions(assumptions)
        if self._tier_obj_proxy.is_active():
            if limit is not None:
                raise NotImplementedError(
                    "time_limit with tier_obj is not supported yet because a single "
                    "budget must cover several lexicographic solves."
                )
            if ls is None:
                ls = "incremental"
            if ls == "incremental" and isinstance(solver, IPAMIRSolver):
                raise ValueError(
                    "Sequential tiered solving requires a solver class or factory, "
                    "not a solver instance."
                )
            self._prepare_encoding()
            if ls == "incremental":
                return self._solve_lex_incremental(
                    assumptions=assumptions,
                    solver=solver,
                    solver_kwargs=solver_kwargs or {},
                    raise_on_abnormal=raise_on_abnormal,
                )
            return self._solve_lex_stratified(
                assumptions=assumptions,
                solver=solver,
                solver_kwargs=solver_kwargs or {},
                raise_on_abnormal=raise_on_abnormal,
            )

        if solver is None and self._soft:
            solver = _resolve_maxsat_backend(maxsat_backend)

        use_incremental = bool(incremental or self._inc_state.bound)
        # One-shot explicit solver path for backend='auto' when caller
        # passes a concrete solver/factory and no incremental backend is bound.
        if (
            use_incremental
            and self._inc_state.mode is None
            and solver is not None
            and not self._soft
            and (backend or "auto").lower() == "auto"
        ):
            use_incremental = False

        # If incremental backend is already bound, always continue incrementally.
        if use_incremental:
            return self._inc_state.solve(
                sat_solver_name=sat_solver_name,
                backend=backend,
                solver=solver,
                solver_kwargs=solver_kwargs or {},
                assumptions=assumptions,
                raise_on_abnormal=raise_on_abnormal,
                sat_upgrade=sat_upgrade,
                time_limit=limit,
            )

        if solver is not None:
            return self._solve_with_hermax_solver(
                solver=solver,
                solver_kwargs=solver_kwargs or {},
                assumptions=assumptions,
                raise_on_abnormal=raise_on_abnormal,
                time_limit=limit,
            )

        if self._soft:
            return self._solve_with_hermax_solver(
                solver=DefaultMaxSATSolver,
                solver_kwargs={},
                assumptions=assumptions,
                raise_on_abnormal=raise_on_abnormal,
                time_limit=limit,
            )

        cnf = self.to_cnf()
        sat_solver = PySATReplaySolver(sat_solver_name)
        sat_solver.ensure_var(cnf.nv)
        for clause in cnf.clauses:
            sat_solver.add_clause(clause)
        result = sat_solver.solve(
            assumptions=self._coerce_assumptions(assumptions),
            time_limit=limit,
        )
        sat_status: str = result.status
        objective_cost = None
        if sat_status == "sat" and self._objective_constant != 0:
            # A constant objective has no soft clauses. SAT can still report
            # its exact optimum without switching to a MaxSAT backend.
            sat_status = "optimum"
            objective_cost = self._format_objective_cost(self._objective_constant)
        return SolveResult(
            self,
            status=sat_status,
            raw_model=result.model,
            cost=objective_cost,
            backend=f"pysat.{sat_solver_name}",
        )

    def _solve_with_hermax_solver(
        self,
        *,
        solver,
        solver_kwargs: dict,
        assumptions: Optional[Sequence[object]],
        raise_on_abnormal: bool,
        time_limit: Optional[float] = None,
        formula_override: Optional[WCNF] = None,
        objective_constant_override: Optional[int | float] = None,
    ) -> SolveResult:
        """Solve via a Hermax ``IPAMIRSolver`` backend (including portfolios)."""

        if formula_override is None:
            formula, soft_gcd = self._to_wcnf_for_solver()
            objective_constant = self._objective_constant
        else:
            formula = formula_override
            soft_gcd = 1
            objective_constant = self._objective_constant if objective_constant_override is None else objective_constant_override
        assumptions_dimacs = self._coerce_assumptions(assumptions)
        formula.nv = max(formula.nv, self._top_id(),
                         max(map(abs, assumptions_dimacs), default=0))
        if soft_gcd > 1 and self._debug_level >= self.DEBUG_COMPILE:
            self._debug(self.DEBUG_COMPILE, f"soft_gcd optimize factor={soft_gcd}")

        def _replay_into_existing_instance(ip_solver: IPAMIRSolver, formula_obj: WCNF) -> None:

            # Preallocation for wrappers that require explicit variable creation.
            next_vid = 0
            try:
                for _ in range(int(formula_obj.nv)):
                    next_vid = int(ip_solver.new_var())
            except NotImplementedError:
                next_vid = int(formula_obj.nv)

            for c in formula_obj.hard:
                ip_solver.add_clause([int(l) for l in c])

            for w, c in zip(formula_obj.wght, formula_obj.soft):
                clause = [int(l) for l in c]
                weight = w
                if len(clause) == 1:
                    ip_solver.add_soft_unit(clause[0], weight)
                    continue

                # Generic non-unit soft replay through explicit relaxation var.
                relax = None
                try:
                    relax = int(ip_solver.new_var())
                    next_vid = max(next_vid, relax)
                except NotImplementedError:
                    next_vid += 1
                    relax = next_vid
                ip_solver.add_soft_relaxed(clause, weight, relax)

        created = False
        if isinstance(solver, IPAMIRSolver):
            if time_limit is not None:
                raise NotImplementedError(
                    "time_limit with a solver instance is only supported by a live "
                    "backend that implements interruption. Pass a solver class for "
                    "one-shot execution."
                )
            if solver_kwargs:
                raise ValueError("solver_kwargs are only supported when passing a solver class/callable.")
            ip_solver = solver
        else:
            if not callable(solver):
                raise TypeError("solver must be an IPAMIRSolver instance, class, or callable factory.")
            if time_limit is not None:
                if solver_kwargs:
                    raise ValueError(
                        "solver_kwargs are not supported for one-shot time-limited execution. "
                        "Configure the solver class directly or use PortfolioSolver."
                    )
                from hermax.portfolio.solver import PortfolioSolver

                ip_solver = PortfolioSolver(
                    [solver],
                    formula=None,
                    per_solver_time_limit_s=time_limit,
                    overall_time_limit_s=time_limit,
                    max_workers=1,
                )
            else:
                ip_solver = solver(formula=None, **solver_kwargs)
            created = True
            if not isinstance(ip_solver, IPAMIRSolver):
                if created:
                    self._safe_close_backend(ip_solver)
                raise TypeError("solver callable must return an IPAMIRSolver instance.")

        try:
            if any(isinstance(w, float) for w in formula.wght) and not bool(getattr(ip_solver, "supports_float_weights", False)):
                raise ValueError(
                    f"{ip_solver.signature()} does not support native floating-point weights; "
                    "call set_objective_precision() or choose a compatible solver."
                )
            _replay_into_existing_instance(ip_solver, formula)
            ip_solver.solve(
                assumptions=assumptions_dimacs,
                raise_on_abnormal=bool(raise_on_abnormal),
                time_limit=time_limit,
            )
            st = ip_solver.get_status()
            status = _map_ipamir_status_to_model_status(st)
            feasible = is_feasible(st)
            raw_model = None
            cost = None
            if feasible:
                raw_model = ip_solver.get_model()
                if raw_model is None:
                    return SolveResult(
                        self,
                        status="error",
                        raw_model=None,
                        cost=None,
                        backend=f"hermax.{ip_solver.signature()}",
                    )
                c = ip_solver.get_cost()
            if feasible:
                cost = self._format_objective_cost(c * soft_gcd + objective_constant)
            backend = f"hermax.{ip_solver.signature()}"
            return SolveResult(self, status=status, raw_model=raw_model, cost=cost, backend=backend)
        finally:
            if created:
                self._safe_close_backend(ip_solver)

    # Keep these factories last so earlier annotations resolve to the built-in types.
    def bool(self, name: Optional[str] = None) -> Literal:
        """Create a Boolean variable and return its positive literal.

        Args:
            name: Optional user-facing identifier. If omitted, an anonymous
                variable name is generated.
        """
        final_name = self._reserve_name(name)
        lit = self._new_literal_pair(final_name)
        self._registry[final_name] = lit
        return lit

    def int(self, name: str, lb: int, ub: int) -> IntVar:
        """Create an integer over ``[lb, ub]`` using the automatic model policy."""
        self._validate_int_domain(lb, ub)
        self._reserve_container_name(name)
        return IntVar(self, name, lb=lb, ub=ub)

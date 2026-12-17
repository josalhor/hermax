from __future__ import annotations
from .compilation.definitions import LiteralDefinitions
from .compilation.boundary import compilation_entry, MaterializationError
from .compilation.compiled_constraint import CompiledConstraint
from hermax.encoder._compiled import EncodedConstraint
from .compilation.incremental_counting import IncrementalCount
import math
import sys
import time
import warnings
from numbers import Integral
from contextlib import contextmanager
from functools import reduce
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Optional, Sequence, cast
from hermax.formula import CNF, WCNF
from hermax.utils import batcher_odd_even_unary_add_network
from hermax.incremental import CoreTrail as DefaultMaxSATSolver
from hermax.non_incremental import RC2 as HermaxRC2
from hermax.core.time_limits import validate_time_limit
from hermax.core.interrupt_recovery import InterruptRecovery
from hermax.core.ipamir_solver_interface import IPAMIRSolver, is_feasible
from hermax.internal.sat_replay import PySATReplaySolver

if TYPE_CHECKING:
    from hermax.encoder import ExactTotalizerPool

from .expressions import (
    AbsExpr,
    Clause,
    ClauseGroup,
    DeferredClauseGroup,
    DivExpr,
    IntRelation,
    Literal,
    MaxExpr,
    ModExpr,
    NValueExpr,
    PBConstraint,
    PBExpr,
    PowerExpr,
    ScaleExpr,
    Term,
    sum_expr,
    _LazyIntExpr,
    _ReifiableClauseGroup,
    _requires_semantic_barrier,
    _ensure_model,
    _ensure_same_model,
    _realized_group,
    _negated_formula,
)
from .variables import (
    AssignmentView,
    BoolDict,
    BoolMatrix,
    BoolMatrixView,
    BoolVector,
    EnumDict,
    EnumMatrix,
    EnumMatrixView,
    EnumVar,
    EnumVector,
    IntDict,
    IntMatrix,
    IntMatrixView,
    IntSetDict,
    IntSetVar,
    IntSetVector,
    IntVar,
    IntVector,
    IntervalVar,
    _validate_enum_choices,
)
from .compilation.encoders import (
    EncodingEvent,
    EncodingProfile,
    _EncoderDispatch,
    _PendingPB,
    _canonical_pb_cache_key,
    _affine_pb_cache_key,
    _affine_pb_normalization,
)
from .objective.soft_store import SoftConstraintStore
from .compilation.facts import ModelFacts
from hermax.internal.pb_normalize import reduce_positive_bound
from .integer.affine import semantic_affine_pair
from .compilation.deferred_pb import DeferredPB, PBCompiler
from ._variable_state import VariableState
from hermax.internal._clause_storage import (
    ClauseStorage as _ClauseStorage,
    to_cnf as _hard_to_cnf,
    to_wcnf as _hard_to_wcnf,
)
from hermax.internal.operation_cache import OperationCache, _Identity, cached_operation
from .globals import automata, circuit_arc, counting, equality, logic, nonlinear, partial_integer
from .globals.common import _group, _integer_items, _values, _physical_value
from .globals.cumulative import cumulative_constraint
from .globals.reservoir import reservoir
from .globals.table import STAR, table
from .integer.binary import aligned_power_of_two_slice, uses_binary_integer
from .compilation.semantic_compare import hard_ladder_order, plan_comparison
from .solving.incremental import _IncrementalCoordinator, _map_ipamir_status_to_model_status
from .solving.result import SolveResult
from .objective.operations import (
    SoftRef,
    _ObjectiveProxy,
    _TierObjectiveProxy,
    ObjectiveTerm,
    apply_soft_weights,
    normalize_prepared_objective,
    prepare_objective,
    validate_soft_constraint,
)
from hermax.internal.kmerge import DEFAULT_KMERGE_CONFIG, KMergeConfig
from .compilation.presolve.compiler import SemanticCompiler
from .compilation.presolve.native_metadata import SemanticGlobal, GlobalFacts
from .globals.ordering import feasible_chain
from .compilation.presolve.hard_units import cofactor_clause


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


class Model:
    """Pure-Python SAT/MaxSAT modeling container.

    ``Model`` stores hard constraints and weighted soft constraints. Other
    modeling objects stay immutable when operators create new values.
    """

    __slots__ = (
        "_variable_state",
        "_definitions",
        "_pending_products",
        "_count_encoder",
        "_hard",
        "_soft_store",
        "_inc_state",
        "_rebuild_on_interrupt",
        "_obj_proxy",
        "_tier_obj_proxy",
        "_operation_cache",
        "_extreme_witnesses",
        "_lazy_extrema",
        "_structure_facts",
        "_deferred_pb",
        "_semantic",
        "_pending_integer_encodings",
        "_auto_commit_pb",
        "_compilation_depth",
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
        self._variable_state = VariableState()
        self._binary_min_domain: int | None = 64
        self._definitions = LiteralDefinitions()
        self._pending_products = []
        self._count_encoder: ExactTotalizerPool | None = None
        self._hard = _ClauseStorage()
        self._soft_store = SoftConstraintStore()
        self._inc_state = _IncrementalCoordinator(self)
        self._rebuild_on_interrupt = False
        self._obj_proxy = _ObjectiveProxy(self)
        self._tier_obj_proxy = _TierObjectiveProxy(self)
        self._operation_cache = OperationCache()
        self._extreme_witnesses = {}
        self._lazy_extrema = {}
        self._structure_facts = ModelFacts()
        self._deferred_pb = DeferredPB()

        self._semantic = SemanticCompiler()
        self._structure_facts._arithmetic = self._semantic.session.facts
        self._pending_integer_encodings = {}
        self._auto_commit_pb = False
        self._compilation_depth = 0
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

    @property
    def _objective_constant(self):
        return self._obj_proxy._offset

    @_objective_constant.setter
    def _objective_constant(self, value):
        # Private compatibility: the objective owns the only stored offset.
        self._obj_proxy._offset = value

    @property
    def _next_id(self):
        return self._variable_state.next_id

    @property
    def _registry(self):
        return self._variable_state.registry

    @property
    def _lits_by_id(self):
        return self._variable_state.lits_by_id

    @property
    def _intvar_threshold_owner_by_litid(self):
        return self._variable_state.threshold_owners

    @property
    def _intvar_eq_owner_by_litid(self):
        return self._variable_state.equality_owners

    @property
    def _container_names(self):
        return self._variable_state.container_names

    @property
    def _const_lits(self):
        return self._variable_state.const_lits

    @property
    def _binary_int_bits(self):
        return self._variable_state.binary_bits

    @property
    def _anon_counter(self):
        return self._variable_state.anon_counter

    @property
    def _soft(self):
        return self._soft_store.rows

    @property
    def _soft_ids(self):
        return self._soft_store.ids

    @property
    def _soft_id_to_index(self):
        return self._soft_store.id_to_index

    @property
    def _soft_raw_weight_by_id(self):
        return dict(enumerate(self._soft_store.raw_weights, 1))

    @property
    def _next_soft_id(self):
        return self._soft_store.next_id

    @property
    def _next_soft_group_id(self):
        return self._soft_store.next_group_id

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

    def physical_inspection(self):
        """Explicitly permit physical inspection, including private encoding views.

        This can permanently select an encoding before presolve; normally prefer
        compile() or the public clause inspection methods.
        """
        return self._compilation_context()

    @contextmanager
    def _compilation_context(self):
        """Reentrant permission for a real compilation/inspection boundary."""
        self._compilation_depth += 1
        try:
            yield
        finally:
            self._compilation_depth -= 1

    def _require_compilation(self, operation: str) -> None:
        if not (self._compilation_depth or self._auto_commit_pb):
            raise MaterializationError(
                f"{operation} outside compilation; use compile(), prepare(), solve(), "
                "or explicit clause inspection"
            )

    def set_eager_compilation(self, enabled: bool) -> None:
        """Select when the constraint compiler commits pending work.

        The default is batch compilation. Eager compilation materializes each
        declared integer and commits after each posting, using the same semantic
        passes with a smaller work budget.
        Switching to eager first commits the existing batch as a batch.
        Integer representations already exposed to the encoder stay stable.
        """
        enabled = bool(enabled)
        if enabled and not self._auto_commit_pb:
            with self._compilation_context():
                self._prepare_encoding()
        self._auto_commit_pb = enabled

    def set_preprocessing(self, enabled: bool) -> None:
        """Enable semantic batch preprocessing (default True).

        Independent of eager compilation. Disabling skips cross-constraint
        inference and semantic rewrites, not normal encoder-local simplification.
        Applies to subsequent compilation of pending work; previously emitted
        clauses and integer representations remain unchanged. Re-enabling does
        not reconstruct facts from batches compiled while disabled.
        """
        self._semantic.check()
        if self._semantic.active:
            raise RuntimeError("Cannot change preprocessing during compilation.")
        self._semantic.enabled = bool(enabled)

    def set_auto_pb_commit(self, enabled: bool) -> None:
        """Select eager compilation (the existing PB scheduling option)."""
        self.set_eager_compilation(enabled)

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
        if (
            self._obj_proxy._has_numeric_weights
            or self._obj_proxy._has_pending_cost()
            or self._obj_proxy._offset
            or self._tier_obj_proxy._tiers
            or self._tier_obj_proxy._has_pending_cost()
        ):
            raise ValueError(
                "Configure objective precision before adding numeric costs; "
                "clear the objective before changing precision."
            )
        scale = 10 ** int(decimals)
        updates = []
        for sid in self._soft_store.ids:
            if self._soft_store.rows[self._soft_store.index_of(sid)][0] <= 0:
                continue
            raw = self._soft_store.raw_weights[sid - 1]
            if raw <= 0:
                continue
            scaled = int(round(raw * scale))
            if scaled <= 0:
                raise ValueError(
                    "Configured precision rounds an existing positive soft weight to zero."
                )
            updates.append((sid, scaled))
        apply_soft_weights(self, dict(updates))
        self._objective_precision_decimals = int(decimals)
        self._objective_precision_scale = scale

    def _coerce_soft_weight(
        self, weight, *, allow_zero: bool = False
    ) -> tuple[int | float, int | float]:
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
        return round(
            float(scaled_cost) / float(self._objective_precision_scale),
            self._objective_precision_decimals,
        )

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
                raise ValueError(
                    "PB/Card constraints require integer coefficients. Use objective precision for fractional objective weights."
                )
        if not self._is_integral_number(expr.constant):
            raise ValueError(
                "PB/Card constraints require integer constants. Use objective precision for fractional objective weights."
            )
        for c, _v in expr.int_terms:
            if not self._is_integral_number(c):
                raise ValueError(
                    "PB/Card constraints require integer coefficients. Use objective precision for fractional objective weights."
                )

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
        return (
            self._obj_proxy._has_pending_cost()
            or bool(self._objective_constant)
            or self._soft_store.has_active
        )

    def _ensure_no_flat_objective_active(self) -> None:
        if self._has_active_flat_objective():
            raise ValueError(
                "model.obj/add_soft and model.tier_obj are mutually exclusive. Clear model.obj first."
            )

    def _ensure_no_tier_objective_active(self) -> None:
        if self._tier_obj_proxy.is_active():
            raise ValueError(
                "model.obj/add_soft and model.tier_obj are mutually exclusive. Clear model.tier_obj first."
            )

    def _reserve_name(self, name: Optional[str]) -> str:
        return self._variable_state.reserve_name(name)

    def fresh_internal_bool(self, debug_name: Optional[str] = None) -> Literal:
        """Return a fresh internal helper literal.

        Internal helpers are intentionally not added to the public model
        registry. ``debug_name`` is advisory only and does not affect identity.
        """
        del debug_name
        name = self._reserve_name(None)
        return self._new_literal_pair(name)

    def canonical_internal_bool(
        self,
        key: object,
        debug_name: Optional[str] = None,
        *,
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
        return self._variable_state.reserve_container_name(name)

    def _assert_names_available(self, *names: str) -> None:
        return self._variable_state.assert_names_available(*names)

    @staticmethod
    def _validate_size(value: int, label: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{label} must be an integer.")
        if value < 0:
            raise ValueError(f"{label} must be non-negative.")

    @staticmethod
    def _validate_int_domain(lb: int, ub: int) -> None:
        if (
            isinstance(lb, bool)
            or isinstance(ub, bool)
            or not isinstance(lb, int)
            or not isinstance(ub, int)
        ):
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
            raise ValueError(
                "int_set() expects exactly one domain specification: (lb, ub) or values."
            )
        if values_spec:
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise TypeError("int_set(values=...) expects a sequence of integers.")
            if any(isinstance(v, bool) or not isinstance(v, int) for v in values):
                raise TypeError("int_set(values=...) expects integers.")
            return
        if (
            isinstance(lb, bool)
            or not isinstance(lb, int)
            or isinstance(ub, bool)
            or not isinstance(ub, int)
        ):
            raise TypeError("int_set(lb=..., ub=...) expects integer bounds.")
        if lb > ub:
            raise ValueError("int_set() requires lb <= ub.")

    def _new_literal_pair(self, name: str, *, var_id: int | None = None, evaluate=None) -> Literal:
        return self._variable_state.new_literal_pair(self, name, var_id=var_id, evaluate=evaluate)

    def _reserve_literal_ids_up_to(self, var_id: int) -> None:
        return self._variable_state.reserve_through(var_id)

    def _reserve_bound_backend_ids(self) -> None:
        if self._inc_state.bound:
            self._reserve_literal_ids_up_to(int(self._inc_state.ip_next_vid))

    def _get_bool_constant_literal(self, value: bool) -> Literal:
        cached = self._variable_state.const_lits.get(bool(value))
        if cached is not None:
            return cached

        name = "__true" if value else "__false"
        # Internal reserved names bypass public reservation checks.
        if name in self._variable_state.registry or name in self._variable_state.container_names:
            # Defensive: if a collision exists something already corrupted the model.
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        lit = self._new_literal_pair(name)
        self._variable_state.registry[name] = lit
        self._variable_state.const_lits[bool(value)] = lit

        # Define the literal's truth value in the hard constraints:
        #   __true  is forced true
        #   __false is forced false
        dim = self._lit_to_dimacs(lit if value else ~lit)
        self._hard.append((dim,))
        self._structure_facts.record_hard_unit(dim)
        return lit

    def _top_id(self) -> int:
        return self._variable_state.next_id - 1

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
        return self._variable_state.find_literal(var_id)

    def _equiv_literals_group(self, a: Literal, b: Literal) -> ClauseGroup:
        """Return a constant-folded literal equivalence ``a <-> b``."""
        true_lit = self._variable_state.const_lits.get(True)
        false_lit = self._variable_state.const_lits.get(False)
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
        self._variable_state.registry[final_name] = lit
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

        Boolean factors use direct gating. For comparisons with constants
        the compiler can encode the comparison directly. The result remains
        an IntVar and can be decoded or used in arithmetic at any time.
        """
        return nonlinear.product(self, x, y, name=name)

    def abs(self, expr, name: Optional[str] = None) -> IntVar:
        """Return an exact absolute-value integer, independent of the objective.

        ``abs(expr)`` is the lazy equivalent. Known signs fold to a linear
        expression; mixed signs use two guarded equalities.
        """
        return nonlinear.absolute(self, expr, name=name)

    @cached_operation(normalize={"x": _realize_integer_source})
    def floor_div(
        self, x: IntVar | _LazyIntExpr, divisor: int, name: Optional[str] = None
    ) -> IntVar:
        """Define the exact quotient integer ``x // divisor``."""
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
        # Reuse already committed bits; never force an unselected source
        # encoding merely to create a derived view.
        if (
            type(x) is IntVar
            and not x._encoding_pending
            and x._compact_owner is None
            and x._offset_source is None
        ):
            view = aligned_power_of_two_slice(x, divisor, remainder=False, name=name)
            if view is not None:
                return view
        out = self.int(self._reserve_name(name), x.lb // divisor, x.ub // divisor)
        # q = floor(x/d) iff d*q <= x < d*q+d.
        self &= divisor * out <= x
        self &= PBExpr.from_item(x) <= divisor * out + divisor - 1
        return out

    def _trunc_div_operand(
        self, x: IntVar | _LazyIntExpr, divisor: int, name: Optional[str]
    ) -> IntVar:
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
            self._variable_state.container_names.remove(name)

    def _new_trunc_remainder(self, x: IntVar, magnitude: int, name: Optional[str]) -> IntVar:
        lb = max(min(x.lb, 0), 1 - magnitude)
        ub = min(max(x.ub, 0), magnitude - 1)
        return self.int(self._reserve_name(name), lb, ub)

    @staticmethod
    def supports_variable_divisor(lower: int, upper: int) -> bool:
        """Check whether both results can be materialized for any dividend.

        Constant quotient comparisons also work on wider domains. A bounded
        dividend can further reduce the number of relevant divisor values.
        """
        return partial_integer.supports_divisor_domain(lower, upper)

    @cached_operation()
    def trunc_div(
        self, x: IntVar | _LazyIntExpr, divisor: int | IntVar, name: Optional[str] = None
    ):
        """Return the quotient rounded toward zero, partial for a variable divisor."""
        if isinstance(divisor, IntVar):
            if name is not None:
                raise ValueError("A variable-divisor expression cannot be named.")
            return partial_integer.variable_trunc(
                self, _realize_integer_source(x), divisor, remainder=False
            )
        x = self._trunc_div_operand(x, divisor, name)
        if divisor == -1:
            return self.scale(x, -1, name=name)
        if divisor < 0:
            return self.scale(self.trunc_div(x, -divisor), -1, name=name)
        if divisor == 1 or x.lb >= 0:
            return self.floor_div(x, divisor, name=name)
        lb, ub = _trunc_quotient(x.lb, divisor), _trunc_quotient(x.ub, divisor)
        out = self.int(self._reserve_name(name), lb, ub)
        key = (Model._new_trunc_remainder, _Identity(x), divisor)
        remainder = self._operation_cache.get_or_create(
            key, lambda: self._new_trunc_remainder(x, divisor, None)
        )
        self &= PBExpr.from_item(x) == divisor * out + remainder
        if x.lb < 0 < x.ub:
            nonnegative = x >= 0
            self &= (PBExpr.from_item(remainder) >= 0).only_if(nonnegative)
            self &= (PBExpr.from_item(remainder) <= 0).only_if(~nonnegative)
        return out

    @cached_operation()
    def trunc_mod(
        self, x: IntVar | _LazyIntExpr, divisor: int | IntVar, name: Optional[str] = None
    ):
        """Return the remainder from truncating division, with the sign of the dividend."""
        if isinstance(divisor, IntVar):
            if name is not None:
                raise ValueError("A variable-divisor expression cannot be named.")
            return partial_integer.variable_trunc(
                self, _realize_integer_source(x), divisor, remainder=True
            )
        x = self._trunc_div_operand(x, divisor, name)
        magnitude = abs(divisor)
        if x.lb >= 0 or magnitude == 1:
            return self.modulo(x, magnitude, name=name)
        self.trunc_div(x, magnitude)
        remainder = self._operation_cache._results[
            (Model._new_trunc_remainder, _Identity(x), magnitude)
        ]
        return remainder if name is None else IntVar._from_offset(remainder, 0, name)

    @cached_operation(normalize={"x": _realize_integer_source})
    def scale(self, x: IntVar | _LazyIntExpr, factor: int, name: Optional[str] = None) -> IntVar:
        """Define the exact scaled integer ``x * factor``."""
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
        out = self.int(
            self._reserve_name(name),
            min(x.lb * factor, x.ub * factor),
            max(x.lb * factor, x.ub * factor),
        )
        self &= PBExpr.from_item(out) == factor * x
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
            return IntVar._from_offset(x, offset, self._reserve_name(name))
        if (
            type(x) is IntVar
            and not x._encoding_pending
            and x._compact_owner is None
            and x._offset_source is None
        ):
            view = aligned_power_of_two_slice(x, divisor, remainder=True, name=name)
            if view is not None:
                return view
        out = self.int(self._reserve_name(name), expr.lb, expr.ub)
        # The direct table encoder is useful for an already committed
        # source. For a pending source retain the affine quotient/remainder
        # relation so presolve can narrow all three domains together.
        if (
            type(x) is IntVar
            and not x._encoding_pending
            and x._offset_source is None
            and not x._binary_primary
            and not out._binary_primary
        ):

            def lower():
                source, result = x._lowering_integer(), out._lowering_integer()
                rows = []
                for value in range(source.lb, source.ub + 1):
                    guard = [~atom for atom in source._exact_value_atoms(value)]
                    remainder = value % divisor
                    if not result.lb <= remainder <= result.ub:
                        rows.append(Clause(self, guard))
                        continue
                    if remainder > result.lb:
                        rows.append(Clause(self, [*guard, result >= remainder]))
                    if remainder < result.ub:
                        rows.append(Clause(self, [*guard, result <= remainder]))
                return ClauseGroup(self, rows)

            self &= SemanticGlobal.from_factory(self, lower)
        else:
            quotient = self.floor_div(x, divisor)
            self &= PBExpr.from_item(out) == x - divisor * quotient
        return out

    def _lazy_extreme(self, items, kind, name=None):
        if name is not None:
            return MaxExpr(self, items, kind, name=name)
        key = kind, frozenset(_Identity(x) for x in items)
        if key not in self._lazy_extrema:
            self._lazy_extrema[key] = MaxExpr(self, items, kind)
        return self._lazy_extrema[key]

    @cached_operation(normalize={"items": tuple}, unordered=("items",))
    def _build_int_aggregate_extreme(
        self, items: Sequence[IntVar], kind: str, name: Optional[str] = None
    ) -> IntVar:
        if not items:
            raise ValueError(f"Cannot compute {kind} of an empty IntVector.")
        if len(items) == 1:
            return items[0]
        assert kind in {"max", "min"}, f"Unknown extreme kind {kind!r}"
        items = tuple({id(item): item for item in items}.values())
        lazy = self._lazy_extrema.get((kind, frozenset(_Identity(x) for x in items)))
        is_max = kind == "max"
        extreme = max if is_max else min
        # Discard operands that cannot change the value, keeping one anchor.
        winner = extreme(items, key=lambda x: x.lb if is_max else x.ub)
        items = tuple(
            x for x in items if x is winner or (x.ub > winner.lb if is_max else x.lb < winner.ub)
        )
        if len(items) == 1:
            return winner if name is None else IntVar._from_offset(winner, 0, name)
        out = self.int(
            self._reserve_name(name), extreme(x.lb for x in items), extreme(x.ub for x in items)
        )
        # A previous sparse aggregate comparison may already expose some
        # exact ranks. Retain their identities without allocating a ladder.
        if lazy is not None and name is None and lazy._ranks:
            out._lazy_predicates = {("ge", k): lit for k, lit in lazy._ranks.items()}
        if lazy is not None and name is None:
            lazy._realized = out

        comparisons = tuple(
            PBExpr.from_item(out) >= item if is_max else PBExpr.from_item(out) <= item
            for item in items
        )

        def lower():
            target = out._lowering_integer()
            sources = tuple(map(_physical_value, items))
            if target._binary_primary or any(x._binary_primary for x in sources):
                witnesses = [self.bool() for _ in sources]
                parts = [
                    PBExpr.from_item(target) >= x if is_max else PBExpr.from_item(target) <= x
                    for x in sources
                ]
                parts.extend(
                    (PBExpr.from_item(target) == x).only_if(w) for x, w in zip(sources, witnesses)
                )
                return _realized_group(_group(self, [*parts, Clause(self, witnesses)]))
            rows = []
            # Emit the two boundary conditions even when presolve selected
            # a singleton or narrowed result interval.
            for k, wanted in ((target.lb, True), (target.ub + 1, False)):
                if (is_max and wanted) or (not is_max and not wanted):
                    if any((x.lb >= k if wanted else x.ub < k) for x in sources):
                        continue
                    rows.append(
                        Clause(
                            self, [x >= k if wanted else x < k for x in sources if x.lb < k <= x.ub]
                        )
                    )
                else:
                    for x in sources:
                        if x.lb < k <= x.ub:
                            rows.append(Clause(self, [x >= k if wanted else x < k]))
                        elif x.ub < k if wanted else x.lb >= k:
                            rows.append(Clause(self, []))
            for k in range(target.lb + 1, target.ub + 1):
                # Native physical rank: don't accidentally reuse a public
                # sparse signal in place of its primary output bit.
                z = target._threshold_lits[k - target.lb - 1]
                if (
                    is_max
                    and any(x.lb >= k for x in sources)
                    or not is_max
                    and any(x.ub < k for x in sources)
                ):
                    rows.append(Clause(self, [z if is_max else ~z]))
                    continue
                cuts = [x >= k for x in sources if x.lb < k <= x.ub]
                rows.extend(Clause(self, [~x, z] if is_max else [~z, x]) for x in cuts)
                rows.append(Clause(self, [~z, *cuts] if is_max else [z, *(~x for x in cuts)]))
            return ClauseGroup(self, rows)

        # The affine consequences participate in planning, but are already
        # enforced by the retained exact native definition.
        self &= SemanticGlobal(
            self,
            lower,
            lambda: _realized_group(_negated_formula(lower())),
            facts=GlobalFacts(rows=comparisons),
        )
        return out

    def _build_int_aggregate_bound(
        self, items: Sequence[IntVar], kind: str, name: Optional[str] = None
    ) -> IntVar:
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
            self &= PBExpr.from_item(left) <= right
        return z

    def _extreme(self, kind, vec_or_items, name: Optional[str] = None) -> IntVar:
        items = (
            tuple(vec_or_items._items)
            if isinstance(vec_or_items, IntVector)
            else tuple(vec_or_items)
        )
        if any(not isinstance(item, (IntVar, Literal, int, _LazyIntExpr)) for item in items):
            raise TypeError(
                f"{kind} requires integer variables, Boolean literals, constants, or lazy integer operations."
            )
        if any(getattr(item, "_model", self) is not self for item in items):
            raise ValueError("Variables belong to different models.")
        if len(items) > 1 and name is not None:
            self._assert_names_available(name)
        items = tuple(self.as_int(_realize_integer_source(item)) for item in items)
        return self._build_int_aggregate_extreme(items, kind, name=name)

    def max(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize the maximum of integer inputs, including lazy operations."""
        return self._extreme("max", vec_or_items, name)

    def min(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize the minimum of integer inputs, including lazy operations."""
        return self._extreme("min", vec_or_items, name)

    def upper_bound(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize one-sided aggregate constrained to be >= all vector items."""
        items = (
            tuple(vec_or_items._items)
            if isinstance(vec_or_items, IntVector)
            else tuple(vec_or_items)
        )
        return self._build_int_aggregate_bound(items, "upper_bound", name=name)

    def lower_bound(self, vec_or_items, name: Optional[str] = None) -> IntVar:
        """Materialize one-sided aggregate constrained to be <= all vector items."""
        items = (
            tuple(vec_or_items._items)
            if isinstance(vec_or_items, IntVector)
            else tuple(vec_or_items)
        )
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
        return IntVector(
            self, name, [self.int(f"{name}[{i}]", lb=lb, ub=ub) for i in range(length)]
        )

    def enum_vector(
        self, name: str, length: int, choices: Sequence[str | int], nullable: bool = False
    ) -> EnumVector:
        """Create a vector of enum variables."""
        self._validate_size(length, "length")
        self._validate_enum_domain(choices, nullable)
        self._assert_names_available(name, *(f"{name}[{i}]" for i in range(length)))
        self._reserve_container_name(name)
        return EnumVector(
            self,
            name,
            [self.enum(f"{name}[{i}]", choices=choices, nullable=nullable) for i in range(length)],
        )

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
            [self.int_set(f"{name}[{i}]", lb=lb, ub=ub, values=values) for i in range(length)],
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

    def enum_dict(
        self, name: str, keys: Sequence, choices: Sequence[str | int], nullable: bool = False
    ) -> EnumDict:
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
            {k: self.int_set(f"{name}[{k!r}]", lb=lb, ub=ub, values=values) for k in keys},
        )

    def int_matrix(self, name: str, rows: int, cols: int, lb: int, ub: int) -> IntMatrix:
        """Create an integer matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._validate_int_domain(lb, ub)
        self._assert_names_available(
            name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols))
        )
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
            isinstance(start, bool)
            or isinstance(duration, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(duration, int)
            or not isinstance(end, int)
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

        The affine definition is lowered by the shared compiler.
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
        varying = [item for item in items_list if item.lb != item.ub]
        out_name = f"{name}_step{len(items_list) - 2}" if name is not None else None
        if not varying:
            return self.as_int(out_lb) if out_name is None else self.int(out_name, out_lb, out_ub)
        if len(varying) == 1:
            item = varying[0]
            offset = out_lb - item.lb
            if offset == 0 and out_name is None:
                return item
            return IntVar._from_offset(item, offset, self._reserve_name(out_name))
        out = self.int(self._reserve_name(out_name), out_lb, out_ub)
        self &= PBExpr.from_item(out) == sum_expr(operands)
        return out

    def count_equal(self, items, value) -> PBExpr:
        """Return the number of items equal to an integer value or variable."""
        return counting.count_equal(self, items, value)

    def among(self, items, values, *, backend="auto") -> PBExpr:
        """Count items in a set of integers.

        ``auto`` uses exact indicators, which yield a cardinality expression.
        ``threshold`` produces a linear expression in threshold literals, which
        can avoid membership variables for ladder-backed integers.
        """
        return counting.among(self, items, values, backend=backend)

    def gcc(self, items, values, occurrences, *, closed=False) -> ClauseGroup:
        """Constrain the occurrence count of each given value."""
        return counting.gcc(self, items, values, occurrences, closed=closed)

    def nvalue(self, items, *, excluded=()):
        """Return the number of distinct values, excluding the given values."""

        return NValueExpr(self, _integer_items(self, items), tuple(_values(excluded)))

    def reservoir(
        self, times, demands, min_capacity, max_capacity, *, presence=None
    ) -> ClauseGroup:
        """Bound the level produced by simultaneous signed resource events.

        The level starts at zero. An absent event contributes nothing.
        """
        return reservoir(self, times, demands, min_capacity, max_capacity, presence)

    def inverse(self, forward, reverse) -> ClauseGroup:
        """Constrain two arrays to be inverse permutations of their indices."""
        return equality.inverse(self, forward, reverse)

    def xor(self, literals) -> ClauseGroup:
        """Require an odd number of the given Boolean literals to be true."""
        return logic.parity(self, literals)

    def ite(self, condition, if_true, if_false) -> ClauseGroup:
        """Require the Boolean branch selected by the condition to be true."""
        return logic.if_then_else(self, condition, if_true, if_false)

    def all_equal(self, items) -> ClauseGroup:
        """Require all items to have the same value."""
        return equality.all_equal(self, items)

    def increasing(self, items, *, strict=False) -> ClauseGroup:
        """Require increasing order, allowing ties unless strict is true."""
        items = _integer_items(self, items)
        return self.vector(items)._increasing(bool(strict)) if items else _group(self, ())

    def decreasing(self, items, *, strict=False) -> ClauseGroup:
        """Require decreasing order, allowing ties unless strict is true."""
        return self.increasing(tuple(reversed(tuple(items))), strict=strict)

    def lex_chain(self, rows, *, strict=False) -> ClauseGroup:
        """Require consecutive rows to be in lexicographic order."""
        vectors = [IntVector(self, None, _integer_items(self, row)) for row in rows]

        if any(len(row) != len(vectors[0]) for row in vectors):
            raise ValueError("Vector lengths differ")
        if len(vectors) > 2 and not feasible_chain(vectors, strict):
            return _group(self, [False])
        return _group(
            self,
            (
                left.lexicographic_less_than(right)
                if strict
                else left.lexicographic_less_or_equal(right)
                for left, right in zip(vectors, vectors[1:])
            ),
        )

    def all_equal_except(self, items, excluded=(0,)):
        """Return equality of all items whose values are not excluded.

        Post the returned constraint with ``model &=``. Excluded values may
        occur freely; conditional enforcement is supported with ``only_if``.
        """
        return equality.all_equal_except(self, items, excluded)

    def all_different_except(self, items, excluded=(0,)):
        """Return distinctness except for repeatable excluded integer values.

        For example, ``all_different_except(items, excluded=(0,))`` allows
        repeated zeros but no repeated nonzero values.
        """
        return equality.all_different_except(self, items, excluded)

    def precedence(self, items, values):
        """Require earlier values to appear before later values.

        With ``values=[1, 2, 3]``, every occurrence of 2 must have a 1
        before it, and every occurrence of 3 must have a 2 before it.
        Values need not occur.
        """
        return automata.precedence(self, items, values)

    def circuit_arcs(
        self, arcs: Iterable[tuple[int | str, int | str, Literal | bool]]
    ) -> ClauseGroup:
        """Require one directed tour visiting every node in the arc list.

        An arc is a triple ``(tail, head, selector)``. Self-loops must be false.
        Post with ``model &=`` or use ``.only_if(guard)`` for conditional posting.
        """
        return circuit_arc.circuit_arcs(self, arcs)

    def circuit(self, successors) -> ClauseGroup:
        """Require one tour through all indices using the given successors."""
        return circuit_arc.circuit_successors(self, _integer_items(self, successors))

    def element(self, items, index):
        """Return a partial zero-based element lookup."""
        return self.nd_element(items, (index,))

    def nd_element(self, array, indices):
        """Return a partial rectangular lookup with per-axis definedness."""
        return partial_integer.nd_element(self, array, indices)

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
        return automata.regular(self, items, transitions, start, accepting)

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
        return automata.mdd(self, items, transitions, start)

    def no_overlap(self, starts, durations, *, backend="auto", presence=None, ends=None):
        """Require tasks with the given starts and durations not to overlap.

        Durations may be nonnegative integers or same-model IntVars.
        Tasks may touch; zero-duration tasks occupy no time.
        If supplied, ends must equal start plus duration for present tasks.
        ``pairwise`` uses precedence disjunctions. The other modes share
        the load-based backends of :meth:`cumulative`.
        """
        starts = tuple(starts)
        return cumulative_constraint(
            self,
            starts,
            durations,
            [1] * len(starts),
            1,
            backend=backend,
            presence=presence,
            ends=ends,
            no_overlap=True,
        )

    def cumulative(
        self,
        starts: Sequence[int | IntVar | Literal],
        durations: Sequence[int | IntVar],
        demands: Sequence[int | IntVar],
        capacity: int | IntVar,
        *,
        backend: str = "auto",
        presence: Sequence[Literal | bool] | None = None,
        ends: Sequence[int | IntVar | Literal] | None = None,
    ) -> ClauseGroup:
        """Require total demand of running tasks not to exceed capacity.

        A task runs from its start (inclusive) to start + duration (exclusive).
        Post the returned constraint with ``model &=``.

        Durations, demands and capacity accept integers or same-model IntVars.
        Variable values must be nonnegative when the constraint holds; zero
        duration consumes no resource. With presence flags, an absent task
        contributes no demand and its duration and demand are unrestricted.
        If supplied, ends must equal start plus duration for present tasks.

        ``time`` checks integer ticks in the start horizon, including for
        binary-backed starts. With fixed arguments and order-encoded starts,
        ``task`` checks the union of possible start ticks. With variable
        arguments or binary-backed starts it checks actual task starts.
        ``auto`` selects a strategy using the domains and encodings.
        """
        return cumulative_constraint(
            self,
            starts,
            durations,
            demands,
            capacity,
            backend=backend,
            presence=presence,
            ends=ends,
        )

    def bool_matrix(self, name: str, rows: int, cols: int) -> BoolMatrix:
        """Create a Boolean matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._assert_names_available(
            name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols))
        )
        self._reserve_container_name(name)
        return BoolMatrix(self, name, rows=rows, cols=cols)

    def enum_matrix(
        self, name: str, rows: int, cols: int, choices: Sequence[str | int], nullable: bool = False
    ) -> EnumMatrix:
        """Create an enum matrix."""
        self._validate_size(rows, "rows")
        self._validate_size(cols, "cols")
        self._validate_enum_domain(choices, nullable)
        self._assert_names_available(
            name, *(f"{name}[{r},{c}]" for r in range(rows) for c in range(cols))
        )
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
        raise TypeError(
            "Model.vector() requires homogeneous items of type Literal, IntVar, EnumVar, or IntSetVar."
        )

    def table(self, items: Sequence, *, allowed: Iterable[Sequence]) -> ClauseGroup:
        """Return a constraint that allows only the given rows.

        Args:
            items: Boolean or integer constants, literals, bounded integers,
                or enum variables from this model. Mixed types are supported.
            allowed: Iterable of rows. Every satisfying assignment must match
                one row after duplicate and impossible rows are removed.

        Hermax chooses between direct rows, compressed patterns and a
        decision diagram based on table structure. Supports ``.iff(literal)``
        and ``.implies(literal)`` as well as conditional enforcement.
        """
        return table(self, items, allowed)

    def short_table(self, items: Sequence, *, allowed: Iterable[Sequence]) -> ClauseGroup:
        """Return a table constraint whose rows may contain the ``STAR`` wildcard."""
        return table(self, items, allowed, wildcards=True)

    def _as_clausegroup(self, constraint) -> ClauseGroup:
        if isinstance(constraint, bool):
            lit = self._get_bool_constant_literal(constraint)
            return ClauseGroup(self, [Clause(self, [lit])])
        if isinstance(constraint, PBConstraint):
            _ensure_model(self, constraint)
            return constraint._compile_clauses()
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
        *,
        raw_weight: Optional[int | float] = None,
    ) -> int:
        if isinstance(clause, Clause):
            clause_dims = tuple(int(x) for x in clause.dimacs if int(x) != 0)
        else:
            clause_dims = tuple(int(x) for x in clause if int(x) != 0)
        return self._soft_store.append(
            weight,
            clause_dims,
            raw_weight=raw_weight,
        )

    def _set_soft_weight_internal(
        self,
        sid: int,
        new_weight: int | float,
        *,
        allow_zero: bool = False,
        allow_when_sat: bool = False,
    ) -> None:
        sid = int(sid)
        if not self._soft_store.contains(sid):
            raise KeyError(f"Unknown soft id {sid!r}")
        if (
            isinstance(new_weight, bool)
            or not isinstance(new_weight, (int, float))
            or not math.isfinite(new_weight)
        ):
            raise ValueError("Soft weight must be finite numeric.")
        if allow_zero:
            if new_weight < 0:
                raise ValueError("Soft weight must be non-negative.")
        else:
            if new_weight <= 0:
                raise ValueError("Soft weight must be positive.")
        idx = self._soft_store.index_of(sid)
        old_w, clause = self._soft_store.rows[idx]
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
        self._soft_store.set_weight(sid, new_weight)

    @property
    def bound_solver(self):
        """The currently bound persistent backend, or None.

        Returns the PySAT solver, IPAMIR solver or portfolio itself. Reading
        this property never compiles the model or initializes a backend.
        Backend-specific inspection APIs (such as PySAT's get_core()) may
        be used. Directly modifying or closing the returned solver is
        unsupported and may invalidate Hermax's internal state.
        """
        state = self._inc_state
        if state.mode == "sat":
            return state.sat_solver
        if state.mode == "maxsat":
            return state.ip_solver
        return None

    def close_incremental(self) -> None:
        """Close any bound incremental backend for this model."""
        self._inc_state.close()

    def __iand__(self, constraint):
        semantic = self._semantic
        if not semantic.active:
            semantic.check()
            _ensure_model(self, constraint)
            if semantic.capture(self, constraint):
                if self._auto_commit_pb:
                    self._commit_pb()
                return self
            result = self._post_hard_now(constraint)
            semantic.observe_unit(self, constraint)
            semantic.observe_post(self, constraint)
            return result
        return self._post_hard_now(constraint)

    @staticmethod
    def _physical_pbexpr(expr):
        # Replace value operands only at the lowering boundary. Derived
        # expressions retain their symbolic descriptions until lowered.
        if not expr.int_terms:
            return expr
        terms = [(w, x._physical_integer() if type(x) is IntVar else x) for w, x in expr.int_terms]
        if all(x is y for (_, x), (_, y) in zip(terms, expr.int_terms)):
            return expr
        return PBExpr._from_terms_trusted(
            expr._model,
            expr.terms,
            expr.constant,
            int_terms=terms,
            collapsed=expr._collapsed,
        )

    def _post_hard_now(self, constraint):
        _ensure_model(self, constraint)
        if isinstance(constraint, PBConstraint) and constraint._compiled is not None:
            # Explicitly inspected formulas already have a physical encoding.
            constraint = constraint._compiled._copy()
        if isinstance(constraint, PBConstraint):
            lhs = self._physical_pbexpr(constraint._lhs)
            rhs = self._physical_pbexpr(constraint._rhs)
            if lhs is not constraint._lhs or rhs is not constraint._rhs:
                constraint = PBConstraint(
                    self, lhs, constraint._op, rhs, conditions=constraint._conditions
                )
        if isinstance(constraint, PBConstraint) and not constraint._conditions:
            bound = nonlinear.hard_abs_upper_bound(constraint)
            if bound is not None:
                source, limit = bound
                self.__iand__(source.is_in(range(-limit, limit + 1)))
                self._structure_facts.record_abs_upper(source, limit)
                return self
            order = hard_ladder_order(constraint)
            if order is not None:
                left, right, offset = order
                facts = self._structure_facts
                if facts.implies_ladder_order(left, right, offset):
                    return self
                self.__iand__(left._ladder_order_implications(right, -offset))
                facts.record_ladder_order(left, right, offset)
                return self
        if isinstance(constraint, _ReifiableClauseGroup):
            parts = constraint._posting_parts()
            if parts is not None:
                for part in parts:
                    self.__iand__(part)
                return self
        hard0 = len(self._hard)
        soft0 = len(self._soft_store.rows)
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
                while isinstance(clauses, DeferredClauseGroup):
                    clauses = clauses._realize()
            self._ensure_deferred_defs_in_group(clauses)
            if isinstance(clauses, ClauseGroup):
                self._register_clausegroup_structure(clauses)
                clauses = clauses._enforcement_rows()
            # Only raw, single hard assertions use this local prefix index.
            # Realize original dependencies first, including those of a
            # satisfied clause, so public predicate definitions never vanish.
            unit = None
            if type(constraint) in (Clause, Literal):
                row = clauses[0]
                facts = self._structure_facts
                if 2 <= len(row) <= 32 and facts.hard_units:
                    reduced = cofactor_clause(row, facts.hard_units)
                    if reduced is None:
                        clauses = ()
                    elif reduced is not row:
                        clauses = (reduced,)
                    if reduced is not row:
                        self._semantic.coverage["hard_clauses_cofactored"] += 1
                if clauses and len(clauses[0]) == 1:
                    unit = clauses[0][0]
            self._hard.extend(clauses)
            if unit is not None:
                self._structure_facts.record_hard_unit(unit)
            if inferred is not None:
                group, exactly_one = inferred
                self._register_amo_group(group, exactly_one=exactly_one)
            if self._debug_level >= self.DEBUG_DELTA:
                self._debug(self.DEBUG_DELTA, f"add_hard count={len(clauses)}")
                if self._debug_level >= self.DEBUG_VERBOSE:
                    for i, c in enumerate(clauses):
                        self._debug(
                            self.DEBUG_VERBOSE, f"  hard[{i}]={self._clause_to_dimacs_list(c)}"
                        )
            self._inc_state.route_deltas(hard0, soft0)
            return self

    def _defer_soft_lowering(self, constraint):
        """Keep compound preferences symbolic until the compilation barrier."""
        if self._auto_commit_pb or self._semantic.active:
            return False
        if isinstance(constraint, DeferredClauseGroup):
            return constraint._compiled is None and (
                _requires_semantic_barrier(constraint)
                or bool(self._pending_integer_encodings or self._pending_products)
            )
        if isinstance(constraint, PBConstraint):
            if constraint._compiled is not None:
                return False
            self._validate_integral_pbexpr(constraint._lhs)
            self._validate_integral_pbexpr(constraint._rhs)
            pending = self._pending_literal_defs
            return bool(
                constraint._lhs.int_terms
                or constraint._rhs.int_terms
                or any(
                    t.literal.id in pending
                    for side in (constraint._lhs, constraint._rhs)
                    for t in side.terms
                )
                or any(g.id in pending for g in constraint._conditions)
            )
        return False

    def _add_soft(
        self,
        weight: int | float,
        constraint,
        *,
        dedup: bool = False,
        raw_weight: Optional[int | float] = None,
    ):
        validate_soft_constraint(self, constraint)
        hard0 = len(self._hard)
        soft0 = len(self._soft_store.rows)
        group_id = self._soft_store.new_group()
        sids: list[int] = []

        def _done():
            if self._debug_level >= self.DEBUG_DELTA:
                hard_delta = len(self._hard) - hard0
                soft_delta = len(self._soft_store.rows) - soft0
                self._debug(
                    self.DEBUG_DELTA, f"add_soft hard_delta={hard_delta} soft_delta={soft_delta}"
                )
                if self._debug_level >= self.DEBUG_VERBOSE:
                    for i, c in enumerate(self._hard[hard0:]):
                        self._debug(
                            self.DEBUG_VERBOSE, f"  hard+[{i}]={self._clause_to_dimacs_list(c)}"
                        )
                    for i, (w, c) in enumerate(self._soft_store.rows[soft0:]):
                        self._debug(
                            self.DEBUG_VERBOSE,
                            f"  soft+[{i}] w={int(w)} cl={self._clause_to_dimacs_list(c)}",
                        )
            self._inc_state.route_deltas(hard0, soft0)
            return sids

        def _find_soft_sid_for_clause(clause: Sequence[int]) -> int | None:
            return self._soft_store.find_first(clause)

        def _append_or_merge_soft(
            weight_i: int | float,
            clause_i: Sequence[int],
            raw_weight_i: Optional[int | float] = None,
        ) -> int:
            if not clause_i:
                clause_i = (self._lit_to_dimacs(self._get_bool_constant_literal(False)),)
            if not dedup:
                return self._append_soft_entry(weight_i, clause_i, raw_weight=raw_weight_i)
            sid_existing = _find_soft_sid_for_clause(clause_i)
            if sid_existing is None:
                return self._append_soft_entry(weight_i, clause_i, raw_weight=raw_weight_i)
            # Accumulate onto existing soft clause.
            idx_existing = self._soft_store.index_of(sid_existing)
            old_w, _old_clause = self._soft_store.rows[idx_existing]
            old_raw = self._soft_store.raw_weights[idx_existing] if old_w > 0 else 0
            if weight_i:
                self._set_soft_weight_internal(
                    sid_existing,
                    old_w + weight_i,
                    allow_zero=False,
                    allow_when_sat=True,
                )
            self._soft_store.raw_weights[idx_existing] = old_raw + (
                weight_i if raw_weight_i is None else raw_weight_i
            )
            return sid_existing

        def realize_definitions(group):
            # In lazy mode the shared barrier realizes all definitions, even
            # those referenced only by soft rows. Do not pin integer owners here.
            if (
                self._auto_commit_pb
                or self._semantic.active
                or not (
                    self._pending_integer_encodings
                    or self._pending_products
                    or self._definitions.requires_compilation(
                        d for row in group._enforcement_rows() for d in row
                    )
                )
            ):
                self._ensure_deferred_defs_in_group(group)

        def _add_soft_group_targeted(group: ClauseGroup) -> None:
            if group.is_empty():
                return
            c0 = group.single_clause_or_none()
            if c0 is not None:
                realize_definitions(group)
                sid = _append_or_merge_soft(weight, c0, raw_weight)
                sids.append(sid)
                return
            # One weighted penalty + gated hard network (targeted relaxation).
            r = self.bool()  # hidden relaxation literal (anonymous)
            sid = _append_or_merge_soft(weight, (self._lit_to_dimacs(~r),), raw_weight)
            sids.append(sid)
            gated = group.only_if(~r)
            realize_definitions(gated)
            self._hard.extend(gated._enforcement_rows())

        # Targeted relaxation for multi-clause structures (including PBConstraint):
        # add one weighted penalty literal and gate the internal network hard.
        if self._defer_soft_lowering(constraint):
            # A single stable penalty ID is available immediately for weight
            # updates. The guarded relation uses the ordinary hard intake.
            r = self.bool()
            self.__iand__(constraint.only_if(~r))
            sids.append(_append_or_merge_soft(weight, (-r.id,), raw_weight))
            return group_id, _done()

        if isinstance(constraint, PBConstraint):
            prepared, _ = self._prepare_pb_constraint(constraint)
            if isinstance(prepared, ClauseGroup):
                _add_soft_group_targeted(prepared)
                return group_id, _done()
            r = self.bool()  # hidden relaxation literal (anonymous)
            sid = _append_or_merge_soft(weight, (self._lit_to_dimacs(~r),), raw_weight)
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
        realize_definitions(group)
        for c in group._enforcement_rows():
            sid = _append_or_merge_soft(weight, c, raw_weight)
            sids.append(sid)
        return group_id, _done()

    def add_soft(self, constraint, weight: int):
        """Deprecated: use a numeric penalty in ``model.obj`` instead."""
        warnings.warn(
            "add_soft() is deprecated; use obj.add(~literal, weight=w), "
            "or reify a compound condition first.",
            FutureWarning,
            stacklevel=2,
        )
        return self.obj._add_preference(constraint, weight)

    def update_soft_weight(self, target, new_weight: int | float) -> None:
        """Deprecated: use obj.update(ref, weight=new_weight)."""
        warnings.warn(
            "update_soft_weight() is deprecated; use obj.update(ref, weight=new_weight).",
            FutureWarning,
            stacklevel=2,
        )
        self._coerce_soft_weight(new_weight, allow_zero=False)
        self.obj._reweight_soft(target, new_weight)

    def _try_reify_cardinality(self, constraint: PBConstraint, indicator: Literal):
        # Use the same semantic plan for reification before any lowering.
        lhs, rhs = self._physical_pbexpr(constraint._lhs), self._physical_pbexpr(constraint._rhs)
        if lhs is not constraint._lhs or rhs is not constraint._rhs:
            constraint = PBConstraint(
                self, lhs, constraint._op, rhs, conditions=constraint._conditions
            )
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
        shared = _EncoderDispatch._try_reify_cardinality(
            self, constraint, indicator, normalized=normalized
        )
        if shared is not None:
            return shared
        return _EncoderDispatch._try_reify_weighted(
            self, constraint, indicator, normalized=normalized
        )

    def _compile_pb_compare(
        self, lhs: PBExpr, op: str, rhs: PBExpr, *, conditions=()
    ) -> ClauseGroup:
        if lhs.int_terms or rhs.int_terms:
            self._require_compilation("arithmetic PB compilation")
        with self.profile_scope("compile_pb_compare", metadata={"op": op}):
            _ensure_model(self, lhs, rhs)
            lhs, rhs = self._physical_pbexpr(lhs), self._physical_pbexpr(rhs)
            semantic = plan_comparison(self, lhs, op, rhs)
            if semantic is not None:
                return CompiledConstraint.guard(semantic.emit(self), conditions)
            direct = self._compile_semantic_affine(lhs, op, rhs, conditions=conditions)
            if direct is not None:
                return direct
            return self._compile_lowered_pb(
                self._lower_hard_pb(lhs),
                op,
                self._lower_hard_pb(rhs),
                conditions=conditions,
            )

    def _compile_semantic_affine(
        self, lhs, op, rhs, *, posting=False, affine=None, shared=False, conditions=()
    ):
        if op == "!=" or self._debug_level >= self.DEBUG_COMPILE:
            # Preserve the detailed literal-level diagnostic output.
            return None
        if affine is None:
            affine = semantic_affine_pair(lhs, rhs)
        if affine is None:
            return None
        self._validate_integral_pbexpr(lhs)
        self._validate_integral_pbexpr(rhs)
        # Affine analysis is purely symbolic. At this native emission boundary
        # the planner has selected any compact domains; commit the remaining
        # full-order owners before specialized encoders request threshold cuts.
        # Otherwise a native count channel builds redundant semantic proxies.
        for owner, _ in affine.items:
            owner._materialize_encoding()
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
            self._debug(
                self.DEBUG_COMPILE,
                f"pb_normalize raw_op={op} -> op={normalized.comparator} bound={normalized.bound} terms=[{terms}]",
            )

    def _compile_lowered_pb(
        self, lhs, op, rhs, *, normalized=None, specialized_checked=False, conditions=()
    ):
        if op == "!=":
            sel = self.bool()
            g_lt = self._compile_lowered_pb(lhs, "<", rhs).only_if(sel)
            g_gt = self._compile_lowered_pb(lhs, ">", rhs).only_if(~sel)
            return CompiledConstraint.guard(g_lt & g_gt, conditions)
        if normalized is None:
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        lits = [self._lit_to_dimacs(lit) for lit in normalized.literals]
        self._debug_normalized_comparison(op, normalized, lits)
        key = _canonical_pb_cache_key(
            normalized.comparator, normalized.bound, lits, normalized.weights
        )
        cached = self._pb_clause_cache.get(key)
        if cached is not None:
            self._debug(self.DEBUG_COMPILE, "pb_cache hit")
            return cached.materialize(conditions)
        self._debug(self.DEBUG_COMPILE, "pb_cache miss")
        compiled = _EncoderDispatch.compile_template(
            self, lhs, op, rhs, normalized=normalized, specialized_checked=specialized_checked
        )
        self._pb_clause_cache[key] = compiled
        return compiled.materialize(conditions)

    @property
    def _pending_pb_constraints(self):
        return self._deferred_pb.pending

    @property
    def _pb_clause_cache(self):
        return self._deferred_pb.cache

    def _defer_pb_constraint(self, constraint: _PendingPB) -> None:
        self._deferred_pb.defer(self, constraint)

    @property
    def _known_amo_groups(self):
        return self._structure_facts.amo.groups

    @property
    def _known_eo_groups(self):
        return self._structure_facts.eo.groups

    def _register_amo_group(self, lits: Sequence[int], *, exactly_one: bool = False) -> None:
        self._structure_facts.register(lits, exactly_one=exactly_one)

    def _register_small_int_eq_family_from_dims(
        self, dims: Sequence[int], *, max_span: int = 8
    ) -> None:
        owners = self._variable_state.equality_owners
        if not owners:
            return
        present: dict[int, tuple[IntVar, set[int]]] = {}
        for dim in dims:
            owner = owners.get(int(dim))
            if owner is None:
                continue
            iv, value = owner
            key = id(iv)
            if key not in present:
                present[key] = (iv, set())
            present[key][1].add(int(value))

        for iv, seen_values in present.values():
            span = int(iv._span())
            if span <= 1 or span > int(max_span) or len(seen_values) < 2:
                continue
            group = [
                int(self._lit_to_dimacs(iv == value)) for value in range(int(iv.lb), int(iv.ub) + 1)
            ]
            self._register_amo_group(group, exactly_one=True)

    def _infer_amo_fact(self, lits, comparator, reduced, *, has_integer_terms=False):
        if comparator not in {"<=", "=="} or reduced.truth is False or reduced.bound != 1:
            return None
        group = []
        all_groupable = not has_integer_terms
        for lit in lits:
            dim = self._lit_to_dimacs(lit)
            if (
                lit.id not in self._variable_state.threshold_owners
                and dim not in self._variable_state.equality_owners
            ):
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
            [w for _, _, w in ranges] + [w for w, _ in booleans],
            comparator,
            bound,
            multiplicities=[last - first + 1 for first, last, _ in ranges] + [1] * len(booleans),
        )
        return self._infer_amo_fact(
            (lit for _, lit in booleans),
            comparator,
            reduced,
            has_integer_terms=True,
        )

    def _prepare_pb_constraint(self, constraint: PBConstraint, infer_facts=False, *, shared=False):
        """One posting boundary: semantic plan, lowered eager route, or normalized pending item."""
        with self.profile_scope("prepare_pb_constraint", metadata={"op": constraint._op}):
            _ensure_model(self, constraint)
            if constraint._compiled is not None:
                return constraint._compiled._copy(), None
            lhs, op, rhs = constraint._lhs, constraint._op, constraint._rhs
            if lhs.int_terms or rhs.int_terms:
                self._require_compilation("arithmetic PB lowering")
            lhs, rhs = self._physical_pbexpr(lhs), self._physical_pbexpr(rhs)

            def gated(group):
                return CompiledConstraint.guard(group, constraint._conditions)

            if len(constraint._conditions) == 1 and not (lhs.int_terms or rhs.int_terms):
                condition = constraint._conditions[0]
                guard = self._lit_to_dimacs(condition)

                def cofactor(side):
                    if not any(term.literal.id == condition.id for term in side.terms):
                        return side
                    self._validate_integral_pbexpr(side)
                    terms = []
                    constant = side.constant
                    for term in side.terms:
                        if term.literal.id != condition.id:
                            terms.append(term)
                        elif self._lit_to_dimacs(term.literal) == guard:
                            constant += term.coefficient
                    return PBExpr(self, terms, constant)

                lhs, rhs = cofactor(lhs), cofactor(rhs)

            semantic = plan_comparison(self, lhs, op, rhs)
            if semantic is not None:
                return gated(semantic.emit(self)), None

            affine = semantic_affine_pair(lhs, rhs) if lhs.int_terms or rhs.int_terms else None
            if affine is not None:
                direct = self._compile_semantic_affine(
                    lhs,
                    op,
                    rhs,
                    posting=True,
                    affine=affine,
                    shared=shared,
                    conditions=constraint._conditions,
                )
                if direct is not None:
                    inferred = (
                        self._infer_semantic_amo_fact(constraint, affine) if infer_facts else None
                    )
                    return direct, inferred

            lazy = any(
                isinstance(item, _LazyIntExpr) for expr in (lhs, rhs) for _, item in expr.int_terms
            )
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
                    group = self._compile_lowered_pb(
                        lhs_r,
                        op,
                        rhs_r,
                        normalized=normalized,
                        specialized_checked=checked,
                        conditions=constraint._conditions,
                    )
                if lazy:
                    constraint._compiled = group._copy()
                return group, inferred

            if lazy or uses_binary_integer(self, lhs_r, rhs_r):
                return compile_eager()
            eager = _EncoderDispatch.try_specialized(
                self, lhs_r, op, rhs_r, normalized=normalized, shared=shared
            )
            if eager is not None:
                return gated(eager), inferred
            if op == "!=":
                return compile_eager()

            def uses_ladder(expr):
                return any(
                    term.literal.id in self._variable_state.threshold_owners
                    and self._lit_to_dimacs(term.literal)
                    not in self._variable_state.equality_owners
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
        if not self._semantic.active:
            self._semantic.flush(self, route=route)

    def _materialize_integer_encodings(self):
        for integer in tuple(self._pending_integer_encodings.values()):
            integer._materialize_encoding()

    def _prepare_objective_definitions(self):
        # Realize symbolic value descriptors, not their physical bits. Their
        # permanent defining rows must participate in presolve before numeric
        # objective lowering asks for a representation.
        for objective in (self._obj_proxy, self._tier_obj_proxy):
            for term in objective._pending_terms:
                expr = term._expression
                if term._weight and isinstance(expr, PBExpr):
                    for coefficient, source in expr.int_terms:
                        if coefficient and isinstance(source, _LazyIntExpr):
                            source._realize()

    def _commit_objectives(self):
        self._obj_proxy._commit_pending()
        self._tier_obj_proxy._commit_pending()

    def _has_pending_objectives(self):
        return bool(self._obj_proxy._pending_terms or self._tier_obj_proxy._pending_terms)

    def _prepare_encoding(self, *, route: bool = True) -> None:
        self._require_compilation("encoding preparation")
        hard0, soft0 = len(self._hard), len(self._soft_store.rows)
        while True:
            self._prepare_objective_definitions()
            self._commit_pb(route=False)
            self._commit_objectives()
            # Objective lowering can post new permanent arithmetic definitions.
            # Let the planner see them before allocating their pending owners.
            if self._semantic.session.pending:
                continue
            # Even unmentioned integers need a representation for decoding.
            self._materialize_integer_encodings()
            while self._pending_products:
                product = self._pending_products.pop()
                try:
                    product._compile_product()
                except BaseException:
                    self._pending_products.append(product)
                    raise
            self._ensure_all_pending_literal_defs_realized()
            # Builders can introduce new symbolic rows or internal integers.
            # Do not export or load a partially compiled model.
            semantic_pending = self._semantic.session.pending
            if not (
                semantic_pending
                or self._deferred_pb.pending
                or self._has_pending_objectives()
                or self._pending_integer_encodings
                or self._pending_products
            ):
                break
        if route:
            self._inc_state.route_deltas(hard0, soft0)

    @compilation_entry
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

    @compilation_entry
    def prepare(
        self,
        *,
        backend: str = "auto",
        sat_solver_name: Optional[str] = None,
        maxsat_backend: Optional[str] = None,
        solver=None,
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
            sat_solver_name=sat_solver_name,
            backend=backend,
            solver=solver,
            solver_kwargs=solver_kwargs,
            sat_upgrade=sat_upgrade,
            explicit=True,
            assumptions=assumptions,
        )

    @compilation_entry
    def to_cnf(self) -> CNF:
        """Export the current hard constraints to a native Hermax CNF.

        Raises:
            ValueError: If the model contains active soft clauses or tier objectives.
        """
        if self._tier_obj_proxy.is_active():
            raise ValueError("Model contains tier objectives; use to_wcnf() instead.")
        if self._soft_store.has_active:
            raise ValueError("Model contains soft clauses; use to_wcnf() instead.")
        self._prepare_encoding()
        if self._soft_store.has_active:
            raise ValueError("Model contains soft clauses; use to_wcnf() instead.")
        cnf = _hard_to_cnf(self._hard)
        cnf.nv = max(cnf.nv, self._top_id())
        return cnf

    @compilation_entry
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
        for weight, _ in self._soft_store.rows:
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
        for weight, clause in self._soft_store.rows:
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

    def _tier_hardening_group(
        self, lit_weights: dict[int, int | float], offset: int | float, bound_scaled: int | float
    ) -> ClauseGroup:
        rhs = bound_scaled - offset
        active = {int(d): w for d, w in lit_weights.items() if w > 0}
        if not active:
            if rhs >= 0:
                return ClauseGroup(self, [])
            return ClauseGroup(self, [Clause(self, [])])
        if len(active) == 1:
            ((dim, w),) = active.items()
            if rhs < 0:
                return ClauseGroup(self, [Clause(self, [])])
            if rhs >= w:
                return ClauseGroup(self, [])
            lit = self._dimacs_to_lit(int(dim))
            return ClauseGroup(self, [Clause(self, [lit])])
        if any(isinstance(w, float) for w in active.values()):
            raise ValueError(
                "Native float weights are not supported by lexicographic PB hardening."
            )
        tier_expr = self._tier_entry_to_pbexpr(active, int(offset))
        return self._compile_pb_compare(tier_expr, "<=", PBExpr(self, [], int(bound_scaled)))

    @staticmethod
    def _i64_max() -> int:
        return (1 << 63) - 1

    def _assert_lex_exclusive_usage(self) -> None:
        if self._tier_obj_proxy.is_active() and self._has_active_flat_objective():
            raise ValueError(
                "model.obj/add_soft and model.tier_obj cannot be active simultaneously."
            )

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
            if capacity > self._i64_max() or (
                isinstance(capacity, float) and not math.isfinite(capacity)
            ):
                raise OverflowError(
                    "Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'."
                )
            max_var.append(int(math.ceil(capacity)))

        bases = [1] * len(tiers)
        i64 = self._i64_max()
        for i in range(len(tiers) - 2, -1, -1):
            factor = int(max_var[i + 1]) + 1
            if factor <= 0:
                factor = 1
            if bases[i + 1] > 0 and bases[i + 1] > i64 // factor:
                raise OverflowError(
                    "Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'."
                )
            bases[i] = int(bases[i + 1]) * int(factor)
            if bases[i] > i64:
                raise OverflowError(
                    "Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'."
                )

        flat_lit_weights: dict[int, int | float] = {}
        flat_offset = 0
        for i, (_idx, lit_weights, offset) in enumerate(tiers):
            b = int(bases[i])
            flat_offset += offset * b
            if abs(flat_offset) > i64 or (
                isinstance(flat_offset, float) and not math.isfinite(flat_offset)
            ):
                raise OverflowError(
                    "Lexicographic stratification offset overflow risk detected. Use lex_strategy='incremental'."
                )
            for dim, w in lit_weights.items():
                ww = w * b
                if ww <= 0:
                    continue
                if ww > i64 or (isinstance(ww, float) and not math.isfinite(ww)):
                    raise OverflowError(
                        "Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'."
                    )
                flat_lit_weights[int(dim)] = flat_lit_weights.get(int(dim), 0) + ww
                combined = flat_lit_weights[int(dim)]
                if combined > i64 or (isinstance(combined, float) and not math.isfinite(combined)):
                    raise OverflowError(
                        "Lexicographic stratification overflow risk detected. Use lex_strategy='incremental'."
                    )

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

    @compilation_entry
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
        # Backend selection depends on compiled soft rows and active tiers.
        if self._has_pending_objectives():
            self._prepare_encoding()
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

        if solver is None and self._soft_store.rows:
            solver = _resolve_maxsat_backend(maxsat_backend)

        use_incremental = bool(incremental or self._inc_state.bound)
        # One-shot explicit solver path for backend='auto' when caller
        # passes a concrete solver/factory and no incremental backend is bound.
        if (
            use_incremental
            and self._inc_state.mode is None
            and solver is not None
            and not self._soft_store.rows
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

        if self._soft_store.rows:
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
            objective_constant = (
                self._objective_constant
                if objective_constant_override is None
                else objective_constant_override
            )
        assumptions_dimacs = self._coerce_assumptions(assumptions)
        formula.nv = max(formula.nv, self._top_id(), max(map(abs, assumptions_dimacs), default=0))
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
                raise ValueError(
                    "solver_kwargs are only supported when passing a solver class/callable."
                )
            ip_solver = solver
        else:
            if not callable(solver):
                raise TypeError(
                    "solver must be an IPAMIRSolver instance, class, or callable factory."
                )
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
            if (
                any(isinstance(w, float) for w in formula.wght)
                and not ip_solver.supports_float_weights
            ):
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
        self._variable_state.registry[final_name] = lit
        return lit

    def int(self, name: str, lb: int, ub: int) -> IntVar:
        """Create an integer over ``[lb, ub]`` using the automatic model policy."""
        self._validate_int_domain(lb, ub)
        self._reserve_container_name(name)
        integer = IntVar(self, name, lb=lb, ub=ub, lazy=True)
        self._variable_state.integer_declarations += 1
        integer._declaration_id = self._variable_state.integer_declarations
        # Declaration is a barrier for its own representation in eager mode.
        # Use the same allocation routine as the batch compiler.
        if self._auto_commit_pb:
            integer._materialize_encoding()
        return integer

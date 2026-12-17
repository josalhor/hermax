import math
import warnings
from typing import TYPE_CHECKING, Sequence, TypedDict

from ..expressions import (
    Literal,
    Term,
    PBExpr,
    PBConstraint,
    Clause,
    ClauseGroup,
    _LazyIntExpr,
)
from ..variables import IntVar
from .integer import lower_integer_objective
from .reduction import (
    reduce_integer_objective,
    reduce_fixed_predicate_objective,
    reduce_boolean_objective,
)

if TYPE_CHECKING:
    from ..core import Model


def apply_soft_weights(model: "Model", updates: dict[int, int], additions=()) -> dict[int, int]:
    """Apply one batch, restoring its weights if the backend fails."""
    hard0, soft0 = len(model._hard), len(model._soft_store.rows)
    previous = {sid: model._soft_store.rows[model._soft_store.index_of(sid)][0] for sid in updates}
    created = {}
    try:
        for dim, weight in additions:
            literal = model._dimacs_to_lit(dim)
            model._ensure_literal_def_realized(literal)
            created[dim] = model._append_soft_entry(weight, Clause(model, [literal]))
        for sid, weight in updates.items():
            if weight != previous[sid]:
                model._set_soft_weight_internal(sid, weight, allow_zero=True, allow_when_sat=True)
        model._inc_state.route_deltas(hard0, soft0)
    except Exception:
        # The backend may have accepted a change before raising. Rebuild it on
        # the next solve; restore only affected weights and disable new entries.
        model.close_incremental()
        for sid, weight in previous.items():
            model._set_soft_weight_internal(sid, weight, allow_zero=True)
        for sid in model._soft_store.ids[soft0:]:
            model._set_soft_weight_internal(sid, 0, allow_zero=True)
        raise
    return created


def validate_numeric_objective(model: "Model", expression) -> None:
    if not isinstance(expression, (Literal, Term, PBExpr, IntVar, _LazyIntExpr, int)):
        raise TypeError(
            "Objective terms must be numeric expressions; reify Boolean constraints with iff() and minimize the resulting literal."
        )
    owner = (
        expression.literal._model
        if isinstance(expression, Term)
        else getattr(expression, "_model", None)
    )
    if owner is not None and owner is not model:
        raise ValueError("Variables belong to different models.")


def validate_soft_constraint(model: "Model", constraint) -> None:
    if not isinstance(constraint, (Literal, Clause, ClauseGroup, PBConstraint, bool)):
        raise TypeError(
            "Soft preferences require a Boolean constraint; use obj.add(expression, weight=...) for numeric costs."
        )
    owner = getattr(constraint, "_model", None)
    if owner is not None and owner is not model:
        raise ValueError("Variables belong to different models.")


def coerce_preference_weight(model: "Model", weight) -> tuple[int | float, int | float]:
    scaled, raw = model._coerce_soft_weight(weight, allow_zero=True)
    if model._objective_precision_decimals is not None and raw > 0 and scaled == 0:
        raise ValueError("Soft weight rounds to zero for current precision.")
    return scaled, raw


def prepare_soft_preference(model: "Model", constraint, weight) -> tuple[int | float, int | float]:
    validate_soft_constraint(model, constraint)
    return coerce_preference_weight(model, weight)


def prepare_objective(model: "Model", constraint) -> PBExpr | IntVar:
    validate_numeric_objective(model, constraint)
    if isinstance(constraint, bool):
        constraint = int(constraint)
    if isinstance(constraint, IntVar):
        return constraint
    try:
        expr = PBExpr.from_item(constraint)
    except TypeError as exc:
        raise TypeError(
            "Objective terms must be numeric expressions; reify Boolean constraints with iff() and minimize the resulting literal."
        ) from exc
    if expr._model is not None and expr._model is not model:
        raise ValueError("Variables belong to different models.")
    return PBExpr(model, list(expr.terms), expr.constant, int_terms=list(expr.int_terms))


def normalize_objective(model: "Model", constraint, *, weight):
    return normalize_prepared_objective(model, prepare_objective(model, constraint), weight=weight)


def normalize_prepared_objective(
    model: "Model", expr: PBExpr | IntVar, *, weight, committed_equalities=False
):
    if (
        model._semantic.enabled
        and model._objective_precision_decimals is None
        and type(weight) is int
    ):
        if committed_equalities:
            expr = reduce_integer_objective(model, expr)
        expr = reduce_fixed_predicate_objective(model, expr)
    if model._objective_precision_decimals is not None:

        def quantize(coefficient):
            if not coefficient:
                return 0
            scaled, _ = model._coerce_soft_weight(abs(coefficient * weight))
            return scaled if coefficient > 0 else -scaled

        if isinstance(expr, IntVar):
            lowered: PBExpr = lower_integer_objective(expr, model) * quantize(1)
        else:
            integer_coefficients: dict[int, tuple[int, IntVar | _LazyIntExpr]] = {}
            for integer_coefficient, integer in expr.int_terms:
                old, _ = integer_coefficients.get(id(integer), (0, integer))
                integer_coefficients[id(integer)] = (old + integer_coefficient, integer)
            lowered = lower_integer_objective(
                PBExpr(
                    model,
                    [Term(quantize(t.coefficient), t.literal) for t in expr.terms],
                    quantize(expr.constant),
                    int_terms=[(quantize(c), x) for c, x in integer_coefficients.values()],
                ),
                model,
            )
        weight = 1
    else:
        lowered = lower_integer_objective(expr, model)
        if type(weight) is int and weight > 0 and model._structure_facts.eo:
            lowered = reduce_boolean_objective(model, lowered)

    lit_weights: dict[int, int | float] = {}
    offset = weight * lowered.constant
    for term in lowered.terms:
        coefficient = term.coefficient
        if coefficient == 0:
            continue
        amount = weight * abs(coefficient)
        if isinstance(amount, float) and not math.isfinite(amount):
            raise ValueError("Objective weight must be finite.")
        if coefficient > 0:
            literal = ~term.literal
        else:
            literal = term.literal
            offset -= amount
        dim = model._lit_to_dimacs(literal)
        lit_weights[dim] = lit_weights.get(dim, 0) + amount
    if isinstance(offset, float) and not math.isfinite(offset):
        raise ValueError("Objective weight must be finite.")
    if offset < 0 and not model._allow_negative_objective_offsets:
        raise ValueError("Negative objective offsets are not supported by current model policy.")

    # A positive constant is represented by an always-violated soft unit.
    if offset > 0:
        dim_false = model._lit_to_dimacs(model._get_bool_constant_literal(False))
        lit_weights[dim_false] = lit_weights.get(dim_false, 0) + offset
        offset = 0
    return lit_weights, offset


def _prepare_weighted_term(model: "Model", expression, weight):
    snapshot = prepare_objective(model, expression)
    weights, offset = (
        normalize_prepared_objective(model, snapshot, weight=weight) if weight else ({}, 0)
    )
    return snapshot, weights, offset


def _defer_numeric(model, expression):
    """Delay numeric objectives until the shared batch barrier.

    Preserve the existing immediate path for Boolean-only objectives unless
    their literals may depend on still-unallocated integer values.
    """
    if model._auto_commit_pb:
        return False
    if isinstance(expression, (IntVar, _LazyIntExpr)):
        return True
    if isinstance(expression, PBExpr):
        if not expression.int_terms and not any(t.coefficient for t in expression.terms):
            return False
        return bool(
            expression.int_terms
            or (
                (model._pending_integer_encodings or model._pending_products)
                and any(
                    t.literal.id in model._pending_literal_defs
                    and t.literal.id not in model._realized_literal_defs
                    for t in expression.terms
                )
            )
            or model._definitions.requires_compilation(t.literal.id for t in expression.terms)
            # Even already physical threshold terms can select a new binary
            # channel during objective normalization. Keep that decision at
            # the compilation barrier rather than inspecting/allocating it here.
            or any(
                t.coefficient
                and (
                    (info := model._intvar_threshold_owner_by_litid.get(t.literal.id)) is not None
                    and info[0].ub - info[0].lb >= 16
                )
                for t in expression.terms
            )
        )
    if isinstance(expression, Term):
        if not expression.coefficient:
            return False
        expression = expression.literal
    return isinstance(expression, Literal) and (
        (
            bool(model._pending_integer_encodings or model._pending_products)
            and expression.id in model._pending_literal_defs
            and expression.id not in model._realized_literal_defs
        )
        or model._definitions.requires_compilation((expression.id,))
    )


def _deferred_term(objective, expression, weight, *, tier=None):
    snapshot = prepare_objective(objective._model, expression)
    term = ObjectiveTerm(objective, snapshot, weight, {}, 0, tier=tier)
    term._pending = True
    objective._pending_terms.append(term)
    return term


class ObjectiveTerm:
    """One numeric objective contribution with an updateable weight."""

    __slots__ = (
        "_objective",
        "_generation",
        "_expression",
        "_weight",
        "_weights",
        "_offset",
        "_tier",
        "_pending",
    )

    def __init__(self, objective, expression, weight, weights, offset, *, tier=None):
        self._objective = objective
        self._generation = objective._generation
        self._expression = expression
        self._weight = weight
        self._weights = weights
        self._offset = offset
        self._tier = tier
        self._pending = False

    def _check_active(self):
        if self._generation != self._objective._generation:
            raise ValueError("This objective term was cleared or replaced.")

    @property
    def weight(self):
        """The non-negative multiplier of this term's fixed expression."""
        self._check_active()
        return self._weight


class SoftRef:
    """Reference handle returned by :meth:`Model.obj.add_soft`."""

    __slots__ = (
        "group_id",
        "soft_ids",
        "_objective",
        "_generation",
        "_weight",
        "_constraint",
        "_precision",
        "_scaled_weight",
    )

    def __init__(
        self,
        group_id: int,
        soft_ids: Sequence[int],
        *,
        objective=None,
        weight=0,
        scaled_weight=0,
        constraint=None,
    ):
        self.group_id = int(group_id)
        self.soft_ids = tuple(int(s) for s in soft_ids)
        self._objective = objective
        self._generation = objective._generation if objective is not None else None
        self._weight = weight
        self._constraint = constraint
        self._scaled_weight = scaled_weight
        self._precision = (
            objective._model._objective_precision_decimals if objective is not None else None
        )

    def _check_active(self):
        if self._objective is None or self._generation != self._objective._generation:
            raise ValueError(
                "This soft preference was cleared or replaced, or has no active objective."
            )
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


class _ObjectiveProxy:
    __slots__ = (
        "_model",
        "_lit_to_sid",
        "_has_numeric_weights",
        "_offset",
        "_generation",
        "_pending_terms",
    )

    def __init__(self, model: "Model"):
        self._model = model
        self._lit_to_sid: dict[int, int] = {}
        # Preserve the precision-lock semantics, including zeroed targets.
        self._has_numeric_weights = False
        self._offset: int | float = 0
        self._generation = 0
        self._pending_terms = []

    def _has_pending_cost(self):
        return any(term._weight or term._weights or term._offset for term in self._pending_terms)

    def _commit_pending(self):
        # Normalize the entire batch before modifying objective weights.
        # If normalization fails no contribution has been applied.
        pending = self._pending_terms
        if not pending:
            return
        prepared = [
            (
                term,
                *normalize_prepared_objective(
                    self._model, term._expression, weight=term._weight, committed_equalities=True
                ),
            )
            if term._weight
            else (term, {}, 0)
            for term in pending
        ]
        committed = 0
        try:
            for term, weights, offset in prepared:
                self._change_lit_weights(
                    weights, offset, old_weights=term._weights, old_offset=term._offset
                )
                term._weights, term._offset, term._pending = weights, offset, False
                committed += 1
        finally:
            # Drop the successful prefix once, including on failure.
            # Repeated front removals are quadratic for large lazy batches.
            del pending[:committed]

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
            if sid is None or not m._soft_store.contains(sid):
                if weight:
                    additions.append((dim, weight))
            else:
                updates[sid] = weight
        return updates, additions

    def _apply_lit_weights(self, lit_weights: dict[int, int | float], offset: int | float):
        m = self._model
        updates = {
            sid: 0
            for sid in m._soft_store.ids
            if m._soft_store.rows[m._soft_store.index_of(sid)][0] > 0
        }
        selected, additions = self._plan_lit_weights(lit_weights)
        updates.update(selected)
        created = apply_soft_weights(m, updates, additions)
        self._lit_to_sid.update(created)
        self._has_numeric_weights = any(weight > 0 for weight in lit_weights.values())
        self._offset = offset
        self._pending_terms.clear()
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
            index = m._soft_store.index_of(sid) if m._soft_store.contains(sid) else None
            current = m._soft_store.rows[index][0] if index is not None else 0
            targets[dim] = (current - old_weight) + new_weight
        updates, additions = self._plan_lit_weights(targets)
        created = apply_soft_weights(m, updates, additions)
        self._lit_to_sid.update(created)
        self._has_numeric_weights |= bool(targets)
        if old_offset != offset:
            self._offset = (self._offset - old_offset) + offset

    def set(self, constraint, *, weight: int | float = 1):
        """Replace the entire objective with a numeric cost expression."""
        self._model._ensure_no_tier_objective_active()
        validate_numeric_objective(self._model, constraint)
        _scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        norm_weight = raw if self._model._objective_precision_decimals is not None else _scaled
        if norm_weight and _defer_numeric(self._model, constraint):
            snapshot = prepare_objective(self._model, constraint)
            self._apply_lit_weights({}, 0)
            _deferred_term(self, snapshot, norm_weight)
            return self
        weights, offset = (
            self._normalize_expr(constraint, weight=norm_weight) if norm_weight else ({}, 0)
        )
        return self._apply_lit_weights(weights, offset)

    def add(self, expression, *, weight=1) -> ObjectiveTerm:
        """Add a numeric cost and return its handle for later weight updates."""
        self._model._ensure_no_tier_objective_active()
        validate_numeric_objective(self._model, expression)
        scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        value = raw if self._model._objective_precision_decimals is not None else scaled
        if _defer_numeric(self._model, expression):
            return _deferred_term(self, expression, value)
        snapshot, weights, offset = _prepare_weighted_term(self._model, expression, value)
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
        if term._pending:
            term._weight = value
            return
        if value and _defer_numeric(m, term._expression):
            term._weight, term._pending = value, True
            self._pending_terms.append(term)
            return
        snapshot, weights, offset = _prepare_weighted_term(self._model, term._expression, value)
        self._change_lit_weights(
            weights, offset, old_weights=term._weights, old_offset=term._offset
        )
        term._expression = snapshot
        term._weight, term._weights, term._offset = value, weights, offset

    def add_soft(self, constraint, weight: int):
        """Deprecated: prefer a condition to hold with its original polarity."""
        warnings.warn(
            "add_soft() is deprecated. For a literal preference use obj.add(~literal, weight=w); "
            "for a compound condition, reify it with iff() and minimize the negated indicator.",
            FutureWarning,
            stacklevel=2,
        )
        return self._add_preference(constraint, weight)

    def _add_preference(self, constraint, weight):
        self._model._ensure_no_tier_objective_active()
        scaled_w, raw_w = prepare_soft_preference(self._model, constraint, weight)
        m = self._model
        if not scaled_w and isinstance(constraint, (Literal, bool)):
            gid = m._soft_store.new_group()
            return SoftRef(gid, [], objective=self, weight=raw_w, constraint=constraint)
        if not scaled_w and not m._defer_soft_lowering(constraint):
            constraint = m._as_clausegroup(constraint)
        gid, sids = m._add_soft(
            scaled_w, constraint, dedup=bool(m._soft_dedup_enabled), raw_weight=raw_w
        )
        # An empty soft group is permanently satisfied, even if its source is mutated.
        return SoftRef(
            gid,
            sids,
            objective=self,
            weight=raw_w if m._objective_precision_decimals is not None else scaled_w,
            scaled_weight=scaled_w,
            constraint=True if not sids else None,
        )

    def update_soft(self, target, new_weight):
        """Deprecated: use obj.update(ref, weight=new_weight)."""
        warnings.warn(
            "update_soft() is deprecated; use obj.update(ref, weight=new_weight).",
            FutureWarning,
            stacklevel=2,
        )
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
            idx = m._soft_store.index_of(sid)
            current = m._soft_store.rows[idx][0]
            m._set_soft_weight_internal(
                sid,
                current - target._scaled_weight + scaled,
                allow_zero=True,
                allow_when_sat=target._scaled_weight == 0,
            )
            m._soft_store.raw_weights[idx] += raw - target._weight
        target._weight = raw if m._objective_precision_decimals is not None else scaled
        target._scaled_weight = scaled

    def clear(self):
        """Clear all numeric costs and soft preferences."""
        m = self._model
        apply_soft_weights(
            m,
            {
                sid: 0
                for sid in m._soft_store.ids
                if m._soft_store.rows[m._soft_store.index_of(sid)][0] > 0
            },
        )
        self._has_numeric_weights = False
        self._offset = 0
        self._pending_terms.clear()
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
    __slots__ = ("_model", "_tiers", "_generation", "_pending_terms")

    def __init__(self, model: "Model"):
        self._model = model
        self._tiers: dict[int, _TierEntry] = {}
        self._generation = 0
        self._pending_terms = []

    def _has_pending_cost(self):
        return any(term._weight or term._weights or term._offset for term in self._pending_terms)

    def _commit_pending(self):
        pending = self._pending_terms
        prepared = [
            (
                term,
                *normalize_prepared_objective(
                    self._model, term._expression, weight=term._weight, committed_equalities=True
                ),
            )
            if term._weight
            else (term, {}, 0)
            for term in pending
        ]
        committed = 0
        try:
            for term, weights, offset in prepared:
                if term._weight or term._weights or term._offset:
                    entry = self._ensure_tier(term._tier)
                    for dim in term._weights.keys() | weights.keys():
                        entry["lit_weights"][dim] = (
                            entry["lit_weights"].get(dim, 0)
                            + weights.get(dim, 0)
                            - term._weights.get(dim, 0)
                        )
                    entry["offset"] += offset - term._offset
                term._weights, term._offset, term._pending = weights, offset, False
                committed += 1
        finally:
            # Drop the successful prefix once, including on failure.
            # Repeated front removals are quadratic for large lazy batches.
            del pending[:committed]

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
        if (
            self._model._objective_precision_decimals is None
            and isinstance(value, float)
            and not value.is_integer()
        ):
            raise ValueError("Fractional tier weights require objective precision.")
        if _defer_numeric(self._model, expression):
            return _deferred_term(self, expression, value, tier=tier)
        snapshot, weights, offset = _prepare_weighted_term(self._model, expression, value)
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
        if (
            self._model._objective_precision_decimals is None
            and isinstance(weight, float)
            and not weight.is_integer()
        ):
            raise ValueError(
                "Fractional updates require objective precision; call set_objective_precision()."
            )
        scaled, raw = self._model._coerce_soft_weight(weight, allow_zero=True)
        value = raw if self._model._objective_precision_decimals is not None else scaled
        if term._pending:
            term._weight = value
            return
        if value and _defer_numeric(self._model, term._expression):
            term._weight, term._pending = value, True
            self._pending_terms.append(term)
            return
        snapshot, weights, offset = _prepare_weighted_term(self._model, term._expression, value)
        entry = self._ensure_tier(term._tier)
        for dim in term._weights.keys() | weights.keys():
            entry["lit_weights"][dim] = (
                entry["lit_weights"].get(dim, 0) + weights.get(dim, 0) - term._weights.get(dim, 0)
            )
        entry["offset"] += offset - term._offset
        term._expression = snapshot
        term._weight, term._weights, term._offset = value, weights, offset

    def add_soft(self, constraint, weight=1, *, tier=0):
        """Deprecated: reify the condition and add its negated indicator as a cost."""
        warnings.warn(
            "add_soft() is deprecated; use tier_obj.add(~indicator, weight=w, tier=t).",
            FutureWarning,
            stacklevel=2,
        )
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
        if self._model._defer_soft_lowering(constraint):
            penalty = self._model.bool()
            self._model &= constraint.only_if(~penalty)
            return self.add(penalty, weight=weight, tier=tier)
        group = self._model._as_clausegroup(constraint)
        if group.is_empty():
            return self.add(0, weight=weight, tier=tier)
        # In lazy mode the compilation barrier realizes these definitions
        # after selecting the primary integer representations.
        if (
            self._model._auto_commit_pb
            or self._model._semantic.active
            or not (
                self._model._pending_integer_encodings
                or self._model._pending_products
                or self._model._definitions.requires_compilation(
                    d for row in group._enforcement_rows() for d in row
                )
            )
        ):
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
        raise TypeError(
            "Weighted tier_obj indexing is no longer supported. "
            "Use tier_obj.add(expression, weight=w, tier=t) or set_lexicographic()."
        )

    def __setitem__(self, key, value):
        self[key]

    def set_lexicographic(self, *expressions):
        """Replace all tiers with numeric costs, highest priority first."""
        self._check_exclusive()
        if any(_defer_numeric(self._model, expr) for expr in expressions):
            snapshots = [prepare_objective(self._model, expr) for expr in expressions]
            self.clear()
            for tier, expr in enumerate(snapshots):
                _deferred_term(self, expr, 1, tier=tier)
            return self
        normalized = [self._normalize_expr(expr, weight=1) for expr in expressions]
        self.clear()
        for tier, (weights, offset) in enumerate(normalized):
            self._tiers[tier] = {"lit_weights": weights, "offset": offset}
        return self

    def clear(self):
        self._tiers.clear()
        self._pending_terms.clear()
        self._generation += 1
        return self

    def is_active(self) -> bool:
        if self._has_pending_cost():
            return True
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
            weight
            for dim, weight in lit_weights.items()
            if not assignment[self._model._dimacs_to_lit(dim)]
        )

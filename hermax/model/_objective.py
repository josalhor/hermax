import math
from typing import TYPE_CHECKING

from .expressions import (
    Literal,
    Term,
    PBExpr,
    PBConstraint,
    Clause,
    ClauseGroup,
    _LazyIntExpr,
    FLOAT_ZERO_TOL,
)
from .variables import IntVar
from ._integer_objective import lower_integer_objective

if TYPE_CHECKING:
    from .core import Model


def apply_soft_weights(
    model: "Model", updates: dict[int, int], additions=()
) -> dict[int, int]:
    """Apply one batch, restoring its weights if the backend fails."""
    hard0, soft0 = len(model._hard), len(model._soft)
    previous = {sid: model._soft[model._soft_id_to_index[sid]][0] for sid in updates}
    created = {}
    try:
        for dim, weight in additions:
            literal = model._dimacs_to_lit(dim)
            model._ensure_literal_def_realized(literal)
            created[dim] = model._append_soft_entry(weight, Clause(model, [literal]))
        for sid, weight in updates.items():
            if weight != previous[sid]:
                model._set_soft_weight_internal(
                    sid, weight, allow_zero=True, allow_when_sat=True
                )
        model._inc_state.route_deltas(hard0, soft0)
    except Exception:
        # The backend may have accepted a change before raising. Rebuild it on
        # the next solve; restore only affected weights and disable new entries.
        model.close_incremental()
        for sid, weight in previous.items():
            model._set_soft_weight_internal(sid, weight, allow_zero=True)
        for sid in model._soft_ids[soft0:]:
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
    return PBExpr(
        model, list(expr.terms), expr.constant, int_terms=list(expr.int_terms)
    )


def normalize_objective(model: "Model", constraint, *, weight):
    return normalize_prepared_objective(
        model, prepare_objective(model, constraint), weight=weight
    )


def normalize_prepared_objective(model: "Model", expr: PBExpr | IntVar, *, weight):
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
            lowered = lower_integer_objective(PBExpr(
                model,
                [Term(quantize(t.coefficient), t.literal) for t in expr.terms
                 if abs(t.coefficient) > (FLOAT_ZERO_TOL if isinstance(t.coefficient, float) else 0)],
                quantize(expr.constant),
                int_terms=[(quantize(c), x) for c, x in integer_coefficients.values()],
            ), model)
        weight = 1
    else:
        lowered = lower_integer_objective(expr, model)

    lit_weights: dict[int, int | float] = {}
    offset = weight * lowered.constant
    for term in lowered.terms:
        coefficient = term.coefficient
        if abs(coefficient) <= (FLOAT_ZERO_TOL if isinstance(coefficient, float) else 0):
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
        raise ValueError(
            "Negative objective offsets are not supported by current model policy."
        )

    # A positive constant is represented by an always-violated soft unit.
    if offset > FLOAT_ZERO_TOL:
        dim_false = model._lit_to_dimacs(model._get_bool_constant_literal(False))
        lit_weights[dim_false] = lit_weights.get(dim_false, 0) + offset
        offset = 0
    elif offset >= -FLOAT_ZERO_TOL:
        offset = 0
    return lit_weights, offset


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
    )

    def __init__(self, objective, expression, weight, weights, offset, *, tier=None):
        self._objective = objective
        self._generation = objective._generation
        self._expression = expression
        self._weight = weight
        self._weights = weights
        self._offset = offset
        self._tier = tier

    def _check_active(self):
        if self._generation != self._objective._generation:
            raise ValueError("This objective term was cleared or replaced.")

    @property
    def weight(self):
        """The non-negative multiplier of this term's fixed expression."""
        self._check_active()
        return self._weight


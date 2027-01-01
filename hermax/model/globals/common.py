"""Shared signals, input normalization and reifiable conjunctions."""

from numbers import Integral

from hermax.internal._clause_storage import ClauseStorage

from ..compilation.circuit import ExactCircuit
from ..expressions import (
    Clause,
    ClauseGroup,
    DeferredClauseGroup,
    Literal,
    _BooleanComposition,
    _ensure_model,
    _requires_deferred_dependencies,
    PBExpr,
)
from ..variables import IntVar, _selected_bounds
from ..compilation.presolve.native_metadata import SemanticGlobal, GlobalFacts


def _flatten(model, parts):
    clauses, amo, eo = ClauseStorage(), [], []
    for part in parts:
        group = model._as_clausegroup(part)
        while isinstance(group, DeferredClauseGroup):
            group = group._realize()
        clauses.extend(group._clauses)
        amo.extend(group._copy_groups(group._amo_groups))
        eo.extend(group._copy_groups(group._eo_groups))
    return ClauseGroup._from_dimacs_trusted(model, clauses, amo_groups=amo, eo_groups=eo)


def _defined(model, formula):
    if isinstance(formula, Literal):
        return formula
    if isinstance(formula, Clause):
        return _or_indicator(model, formula.literals)
    flag = model.bool()
    model._register_literal_definition(
        flag,
        formula.iff(flag) if hasattr(formula, "iff") else model._as_clausegroup(formula).iff(flag),
    )
    return flag


def _group(model, parts):
    parts = tuple(parts)

    def violation():
        return Clause(model, [~_defined(model, part) for part in parts])

    result = _BooleanComposition(
        model,
        lambda: _flatten(model, parts),
        lambda: model._as_clausegroup(violation()),
        iff_builder=lambda flag: violation().iff(~flag),
    )
    result._semantic_deferred = _requires_deferred_dependencies(*parts)
    return result


def _or_indicator(model, literals):
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.or_many(literals)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _constant_value(model, literal):
    """The truth of a model-owned constant literal, or None."""
    for truth, constant in model._const_lits.items():
        if literal.id == constant.id:
            return truth == (literal.polarity == constant.polarity)
    return None


def _and_indicator(model, left, right):
    for literal, other in ((left, right), (right, left)):
        truth = _constant_value(model, literal)
        if truth is not None:
            return other if truth else literal
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.and2(left, right)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _excluded(model, x, values):
    return _or_indicator(model, [x == value for value in values if x.lb <= value <= x.ub])


def _post_selected_bounds(model, items, out):
    """Propagate what all candidates for a selected value agree on."""
    model.__iand__(
        _defer_global(model, lambda: ClauseGroup(model, _selected_bounds(model, items, "==", out)))
    )


def _integer_items(model, items):
    return tuple(model.as_int(int(x) if isinstance(x, Integral) else x) for x in items)


def _values(values):
    values = tuple(values)
    if any(isinstance(v, bool) or not isinstance(v, Integral) for v in values):
        raise TypeError("Expected integer values.")
    return sorted(set(map(int, values)))


def _boolean_inputs(model, inputs):
    if any(not isinstance(value, (Literal, bool)) for value in inputs):
        raise TypeError("Expected Boolean literals or constants.")
    _ensure_model(model, *inputs)


def _physical_value(value):
    """Use a committed compact owner only in the lowering layer."""

    return value._lowering_integer() if type(value) is IntVar else value


def _defer_global(model, factory, *, facts=None):
    """Schedule exact native enforcement and optional trusted facts.

    Validation and input snapshots belong to the public entry point.
    The factory chooses its native encoding using committed physical domains.
    """
    if not model._semantic.active:
        return SemanticGlobal.from_factory(model, factory, facts=facts)
    return factory()


def _permutation_facts(items, *, exclude_diagonal=False):
    """Range and injectivity laws shared by inverse and successor circuits."""

    size = len(items)
    rows = []
    relations = [(items, None)] if items else []
    for i, x in enumerate(items):
        expr = PBExpr.from_item(x)
        if x.lb < 0:
            rows.append(expr >= 0)
        if x.ub >= size:
            rows.append(expr < size)
        if exclude_diagonal and size <= 256 and x.lb <= i <= x.ub:
            relations.append(
                ((x,), tuple((v,) for v in range(max(0, x.lb), min(size, x.ub + 1)) if v != i))
            )
    return GlobalFacts(tuple(rows), tuple(relations))

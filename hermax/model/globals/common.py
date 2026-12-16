"""Shared signals, input normalization and reifiable conjunctions."""

from numbers import Integral

from ..compilation.circuit import ExactCircuit
from ..expressions import (
    Clause,
    ClauseGroup,
    DeferredClauseGroup,
    Literal,
    _BooleanComposition,
    _ensure_model,
    _requires_semantic_barrier,
)


def _flatten(model, parts):
    clauses, amo, eo = [], [], []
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
    result._semantic_deferred = (
        any(map(_requires_semantic_barrier, parts))
        or model._definitions.requires_compilation(
            part.id for part in parts if isinstance(part, Literal))
    )
    return result


def _or_indicator(model, literals):
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.or_many(literals)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _and_indicator(model, left, right):
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.and2(left, right)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _excluded(model, x, values):
    return _or_indicator(model, [x == value for value in values if x.lb <= value <= x.ub])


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
    from ..variables import IntVar

    return value._lowering_integer() if type(value) is IntVar else value


def _defer_global(model, factory):
    """Schedule an opaque exact relation without exposing a second compiler.

    Validation and input snapshots belong to the public entry point.
    The factory chooses its native encoding using committed physical domains.
    """
    if not model._semantic.active:
        from ..compilation.presolve.native_metadata import SemanticGlobal

        return SemanticGlobal.from_factory(model, factory)
    return factory()

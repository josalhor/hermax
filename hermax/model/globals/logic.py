"""Parity and conditional Boolean constraints."""

from itertools import product

from ..compilation.circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, Literal, _BooleanComposition
from .common import _boolean_inputs, _flatten


def parity(model, literals):
    literals = tuple(literals)
    _boolean_inputs(model, literals)
    with ExactCircuit(model, shared=True) as circuit:
        flip, inputs = circuit.parity_inputs(literals)
        if len(inputs) > 3:
            prefix = circuit.xor_many(inputs[:-1])
            if isinstance(prefix, bool):
                flip ^= prefix
                inputs = inputs[-1:]
            else:
                inputs = [prefix, inputs[-1]]

    def build(odd):
        return ClauseGroup._from_dimacs_trusted(
            model,
            (
                tuple(
                    -model._lit_to_dimacs(lit) if value else model._lit_to_dimacs(lit)
                    for lit, value in zip(inputs, assignment)
                )
                for assignment in product((False, True), repeat=len(inputs))
                if ((sum(assignment) % 2 == 1) ^ flip) != odd
            ),
        )

    result = _BooleanComposition(model, lambda: build(True), lambda: build(False))
    result._semantic_deferred = model._definitions.requires_compilation(lit.id for lit in inputs)
    return result


def if_then_else(model, condition, if_true, if_false):
    _boolean_inputs(model, (condition, if_true, if_false))

    def negate(x):
        return not x if isinstance(x, bool) else ~x

    def build(positive):
        then = if_true if positive else negate(if_true)
        otherwise = if_false if positive else negate(if_false)
        rows = []
        if then is otherwise:
            clauses = ((then,),)
        else:
            clauses = ((negate(condition), then), (condition, otherwise))
        for operands in clauses:
            dims = {model._lit_to_dimacs(x) for x in operands if not isinstance(x, bool)}
            if any(x is True for x in operands) or any(-dim in dims for dim in dims):
                continue
            rows.append(tuple(sorted(dims)))
        return ClauseGroup._from_dimacs_trusted(model, rows)

    def equivalence(flag):
        parts = [build(True).only_if(flag), build(False).only_if(~flag)]
        # Consensus clauses propagate the output when both arms agree.
        if (
            isinstance(if_true, Literal)
            and isinstance(if_false, Literal)
            and if_true.id != if_false.id
            and isinstance(condition, Literal)
        ):
            parts.extend(
                (
                    Clause(model, [~if_true, ~if_false, flag]),
                    Clause(model, [if_true, if_false, ~flag]),
                )
            )
        return _flatten(model, parts)

    result = _BooleanComposition(
        model, lambda: build(True), lambda: build(False), iff_builder=equivalence
    )
    result._semantic_deferred = model._definitions.requires_compilation(
        lit.id for lit in (condition, if_true, if_false) if isinstance(lit, Literal)
    )
    return result

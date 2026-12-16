from typing import TYPE_CHECKING

from hermax.encoder._integer_sum.encoding import bit_channels
from ..expressions import ClauseGroup

if TYPE_CHECKING:
    from ..variables import IntVar


def binary_view(owner: "IntVar") -> tuple[int, ...]:
    view = owner._binary_view
    if view is not None:
        return view
    model = owner._model
    if owner.ub - owner.lb > 1:
        model._require_compilation("integer binary channel materialization")
    chain = owner._threshold_ids()
    if len(chain) <= 1:
        view = tuple(chain)
    else:
        width = len(chain).bit_length()
        literals = [model.fresh_internal_bool() for _ in range(width - 1)]
        # The highest bit is the existing threshold at its power of two.
        bits = (*[lit.id for lit in literals], chain[(1 << (width - 1)) - 1])
        definitions = dict(bit_channels(chain, bits))
        # Definitions stay unconditional when the arithmetic constraint is guarded.
        for lit in literals:
            group = ClauseGroup._from_dimacs_trusted(model, definitions[lit.id])
            model._register_literal_definition(lit, group)
        view = bits
    owner._binary_view = view
    return view


def binary_view_ready(owner: "IntVar") -> bool:
    # Products have a separate deferred representation. Asking whether
    # their view exists must not invoke their materializing slot fallback.
    if getattr(owner, "_ready", True) is False:
        return False
    owner = owner._encoding_owner()
    if owner._encoding_pending:
        return False
    if owner._binary_primary:
        return True
    if owner.ub - owner.lb <= 1:
        return True
    view = owner._binary_view
    return view is not None and all(bit in owner._model._realized_literal_defs for bit in view[:-1])

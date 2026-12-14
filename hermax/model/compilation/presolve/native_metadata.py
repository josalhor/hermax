"""Native-only provenance marker: only the exact, positive all-different group
has metadata. Gating, negation and composition return ordinary group types.
In-place extension invalidates _negative, so it is never trusted by the observer.
"""

from ...expressions import _ReifiableClauseGroup


class SemanticDistinct(_ReifiableClauseGroup):
    __slots__ = ("_arithmetic_items", "_arithmetic_owner")

    def __init__(self, model, positive, negative, items):
        super().__init__(model, positive, negative)
        self._arithmetic_items = tuple(items)
        bound_owner = getattr(positive, "__self__", None)
        self._arithmetic_owner = bound_owner if bound_owner is not None else positive

    def _arithmetic_valid(self):
        current = getattr(self._arithmetic_owner, "_items", ())
        return len(current) == len(self._arithmetic_items) and all(
            a is b for a, b in zip(current, self._arithmetic_items)
        )

"""Unposted compiler templates, independent of generic clause operations."""
from dataclasses import dataclass

from ..expressions import ClauseGroup, _ensure_same_model_pair_fast


@dataclass(frozen=True, slots=True)
class CompiledConstraint:
    _group: ClauseGroup
    # None means the entire fragment is enforcement. Empty tuple means
    # every row is an unconditional definition.
    enforcement_rows: tuple[int, ...] | None = None

    @staticmethod
    def guard(group, conditions):
        for condition in conditions:
            group = group.only_if(condition)
        return group

    @classmethod
    def from_group(cls, group, enforcement_rows=None):
        # The cache must not expose a mutable wrapper to callers.
        return cls(group._copy(), enforcement_rows)

    def materialize(self, conditions=()) -> ClauseGroup:
        group = self._group
        if not conditions:
            return group._copy()
        if self.enforcement_rows is None:
            return self.guard(group, conditions)
        model = group._model
        rows = group._enforcement_rows()
        for condition in conditions:
            _ensure_same_model_pair_fast(group, condition)
            rows = rows.with_literal(-model._lit_to_dimacs(condition),
                                     rows=self.enforcement_rows)
        # A guarded fragment publishes no unconditional structural facts.
        return ClauseGroup._from_dimacs_trusted(model, rows)

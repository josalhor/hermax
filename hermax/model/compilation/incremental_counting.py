"""Model-facing persistent, demand-driven exact Boolean counts."""

from __future__ import annotations

from numbers import Integral
from typing import TYPE_CHECKING, Iterable

from hermax.encoder import ExactTotalizer, ExactTotalizerDelta, ExactTotalizerPool

from .circuit import ExactCircuit
from ..expressions import ClauseGroup, Literal, _ensure_model

if TYPE_CHECKING:
    from ..core import Model


def _dimensions(model, literals):
    literals = list(literals)
    if any(not isinstance(lit, Literal) for lit in literals):
        raise TypeError("count() expects Boolean literals.")
    _ensure_model(model, *literals)
    return [model._lit_to_dimacs(lit) for lit in literals]


class IncrementalCount:
    """A fixed sum of Boolean literal occurrences with a growing encoding.

    Comparisons with integer constants return exact model-owned literals.
    Extension and merge return new counts; existing predicates keep their
    original meaning. Repeated inputs are counted repeatedly.
    """

    __slots__ = ("_model", "_encoder", "_scope", "_scope_key", "_first_literal")
    # DSL comparisons produce literals, so counts cannot be dictionary keys.
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, model: Model, literals: Iterable[Literal]):
        dims = _dimensions(model, literals)
        self._model = model
        if model._count_encoder is None:
            model._count_encoder = ExactTotalizerPool()
        self._encoder = model._count_encoder.count(dims)
        self._scope = tuple(dims)
        self._first_literal = dims[0] if dims else None
        self._scope_key = None

    @classmethod
    def _from_encoder(cls, model, encoder: ExactTotalizer, scope, first_literal):
        result = cls.__new__(cls)
        result._model = model
        result._encoder = encoder
        result._scope = scope
        result._first_literal = first_literal
        result._scope_key = None
        return result

    @property
    def size(self) -> int:
        """Number of literal occurrences in this count."""
        return self._encoder.size

    def extend(self, literals: Iterable[Literal]) -> IncrementalCount:
        """Return a new count containing these additional occurrences."""
        dims = _dimensions(self._model, literals)
        encoder = self._encoder.extend(dims)
        first = self._first_literal if self.size or not dims else dims[0]
        return self._from_encoder(self._model, encoder, (self._scope, tuple(dims)), first)

    def merge(self, other: IncrementalCount) -> IncrementalCount:
        """Return the sum of two counts, sharing their existing trees."""
        if not isinstance(other, IncrementalCount):
            raise TypeError("merge() expects an IncrementalCount.")
        _ensure_model(self._model, other)
        encoder = self._encoder.merge(other._encoder)
        first = self._first_literal if self.size else other._first_literal
        return self._from_encoder(self._model, encoder, (self._scope, other._scope), first)

    @staticmethod
    def _bound(k):
        if isinstance(k, bool) or not isinstance(k, Integral):
            raise TypeError("Count comparisons require an integer bound.")
        return int(k)

    def _publish(self, delta: ExactTotalizerDelta):
        model = self._model
        # Reserve even if publication fails: published IDs must never be reused.
        model._reserve_literal_ids_up_to(delta.top_id)
        if len(delta.clauses):
            group = ClauseGroup._from_dimacs_trusted(model, delta.clauses)
            model._definitions.publish_packed(
                model, group, delta.first_id, delta.top_id, delta.dependencies
            )

    def _has_exact_one_scope(self):
        facts = self._model._structure_facts.eo
        if not facts or self.size < 2 or not facts.has_member(self._first_literal):
            return False
        if self._scope_key is None:
            # Merge and extend keep the original scopes without copying
            # their leaves. Flatten only when exact-one facts can apply.
            pending = [self._scope]
            dims = []
            while pending:
                scope = pending.pop()
                if scope and isinstance(scope[0], tuple):
                    pending.extend(scope)
                else:
                    dims.extend(scope)
            self._scope_key = (
                tuple(sorted(dims)) if len({abs(lit) for lit in dims}) == len(dims) else ()
            )
        return self._scope_key in facts.groups

    def _thresholds(self, ranks):
        delta = self._encoder.thresholds(
            ranks,
            top_id=self._model._top_id(),
            publish=self._publish,
            _verified_exact_one=self._has_exact_one_scope(),
        )
        return tuple(
            v if isinstance(v, bool) else self._model._dimacs_to_lit(v) for v in delta.outputs
        )

    @staticmethod
    def _as_literal(circuit, value):
        if isinstance(value, Literal):
            return value
        true = circuit.define(("incremental_count_true",), lambda out: ((out,),))
        return true if value else ~true

    def threshold(self, k: int) -> Literal:
        """Return a literal equivalent to this count being at least k."""
        k = self._bound(k)
        (value,) = self._thresholds((k,))
        if isinstance(value, Literal):
            return value
        with ExactCircuit(self._model, shared=True) as circuit:
            return self._as_literal(circuit, value)

    def __ge__(self, k):
        return self.threshold(k)

    def __gt__(self, k):
        return self.threshold(self._bound(k) + 1)

    def __le__(self, k):
        return ~self.threshold(self._bound(k) + 1)

    def __lt__(self, k):
        return ~self.threshold(k)

    def __eq__(self, k):
        k = self._bound(k)
        lo, hi = self._thresholds((k, k + 1))
        with ExactCircuit(self._model, shared=True) as circuit:
            hi = not hi if isinstance(hi, bool) else ~hi
            return self._as_literal(circuit, circuit.and2(lo, hi))

    def __ne__(self, k):
        return ~(self == k)

    def __bool__(self):
        raise TypeError("Compare the count with an integer to obtain a predicate.")

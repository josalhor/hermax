"""Native semantic descriptors and trusted producer metadata."""

from dataclasses import dataclass

from ...expressions import (
    _ReifiableClauseGroup,
    _realized_group,
    _negated_formula,
    _snapshot_formula,
)


@dataclass(frozen=True, slots=True)
class GlobalFacts:
    """Trusted consequences of the positive hard constraint.

    Rows are ordinary immutable affine comparisons. Relations are
    (integer owners, relation descriptor): tuples, AllDifferent (None),
    cardinality bounds or a layered language.
    These are analysis premises, not additional enforcement payloads.
    """

    rows: tuple = ()
    relations: tuple = ()
    exact: bool = False  # conjunction of all supplied facts is equivalent


class SemanticGlobal(_ReifiableClauseGroup):
    """Deferred enforcement with optional positive-hard semantic facts."""

    __slots__ = ("_posting_factory", "_facts", "_facts_valid")
    _semantic_native = True

    def __init__(self, model, positive, negative, *, iff_builder=None, facts=None, valid=None):
        super().__init__(model, positive, negative, iff_builder=iff_builder)
        self._facts, self._facts_valid = facts or GlobalFacts(), valid

    def facts(self):
        if self._negative is None or (self._facts_valid is not None and not self._facts_valid()):
            return GlobalFacts()
        return self._facts

    @classmethod
    def from_factory(cls, model, factory, *, facts=None):
        # Both polarities share one encoding plan. A factory is consumed only
        # at a clause observation or at the normal compilation barrier.
        cache = []

        def relation():
            if not cache:
                cache.append(factory())
            return cache[0]

        result = SemanticGlobal(
            model,
            lambda: _realized_group(relation()),
            lambda: _realized_group(_negated_formula(relation())),
            iff_builder=lambda flag: relation().iff(flag),
            facts=facts,
        )
        result._posting_factory = relation
        return result

    def _posting_parts(self):
        # Positive hard posting can have a cheaper enforcement path than
        # full clause inspection/reification (e.g. cumulative pairwise).
        # This hook is called by _post_hard_now, after semantic planning.
        factory = getattr(self, "_posting_factory", None)
        if self._compiled is not None or self._negative is None or factory is None:
            return None
        relation = factory()
        if isinstance(relation, _ReifiableClauseGroup):
            return relation._posting_parts()
        return None

    def _preserve_deferred(self, group):
        if self._compiled is not None or self._negative is None:
            return group
        return SemanticGlobal.from_factory(self._model, lambda: group)

    def only_if(self, condition):
        return self._preserve_deferred(super().only_if(condition))

    def __invert__(self):
        return self._preserve_deferred(super().__invert__())

    def implies(self, target):
        return self._preserve_deferred(super().implies(target))

    def iff(self, indicator):
        return self._preserve_deferred(super().iff(indicator))


_NEGATE = {"==": "!=", "!=": "==", "<=": ">", "<": ">=", ">=": "<", ">": "<="}


def plain_terms(comparison, model, IntVar, *, strict=False):
    """Extract signed integral terms without realizing any representation.

    Strict capture preserves foreign-owner errors; metadata recognition
    merely rejects the same unsupported shape. Raw multiplicity is retained.
    """
    if comparison._op not in _NEGATE:
        return None
    bt, it, constant = [], [], 0
    for side, sign in ((comparison._lhs, 1), (comparison._rhs, -1)):
        if type(side.constant) is not int:
            return None
        constant += sign * side.constant
        for a, x in side.int_terms:
            if type(a) is not int or type(x) is not IntVar or x._is_view:
                return None
            if x._model is not model:
                if strict:
                    raise ValueError("foreign integer owner")
                return None
            if a:
                it.append((sign * a, x))
        for t in side.terms:
            if type(t.coefficient) is not int:
                return None
            if t.literal._model is not model:
                if strict:
                    raise ValueError("foreign literal")
                return None
            if t.coefficient:
                bt.append((sign * t.coefficient, t.literal))
    return bt, it, constant


def plain_affine(comparison, IntVar):
    return (
        any(side.int_terms for side in (comparison._lhs, comparison._rhs))
        and plain_terms(comparison, comparison._model, IntVar) is not None
    )


def opposite(comparison):
    """Complement the unguarded comparison, not its implication."""
    return comparison._derive(_NEGATE[comparison._op])


class SemanticComparison(_ReifiableClauseGroup):
    """ClauseGroup-shaped front end to the ordinary immutable PB descriptor.

    Hard posting can consume the descriptor without CNF. Explicit clause
    inspection, soft/composed use and unsupported shapes use the normal builder.
    In-place mutation invalidates the descriptor via the inherited flag.
    """

    __slots__ = ("_comparison",)
    _semantic_native = True

    def __init__(self, comparison):
        self._comparison = comparison

        def negative():
            group = opposite(comparison)._compile_clauses()
            for guard in comparison._conditions:
                group = group & guard
            return group

        super().__init__(comparison._model, comparison._compile_clauses, negative)

    def _pending_comparison(self):
        if self._negative is not None and self._compiled is None:
            return self._comparison
        return None

    def only_if(self, condition):
        c = self._pending_comparison()
        if c is not None:
            return SemanticComparison(c.only_if(condition))
        return super().only_if(condition)

    def __invert__(self):
        c = self._pending_comparison()
        if c is not None and not c._conditions:
            return SemanticComparison(opposite(c))
        return super().__invert__()

    def iff(self, indicator):
        c = self._pending_comparison()
        if c is not None:
            return c.iff(indicator)
        return super().iff(indicator)

    def reify(self, indicator):
        return self.iff(indicator)


class SemanticReification(_ReifiableClauseGroup):
    """Exact equivalence of a literal and an unguarded affine comparison.

    Both directions are retained. The reverse of equality is a disequality,
    not another equality; unsupported consequents remain opaque to inference.
    """

    __slots__ = ("_parts",)
    _semantic_native = True

    def __init__(self, comparison, indicator):
        if comparison._conditions:
            raise ValueError("expected an unguarded comparison")
        inverse = opposite(comparison)
        self._parts = (comparison.only_if(indicator), inverse.only_if(~indicator))

        def positive():
            a, b = self._parts
            return a._compile_clauses() & b._compile_clauses()

        def negative():
            return (
                comparison.only_if(~indicator)._compile_clauses()
                & inverse.only_if(indicator)._compile_clauses()
            )

        super().__init__(comparison._model, positive, negative)

    def _pending_parts(self):
        if self._negative is not None and self._compiled is None:
            return self._parts
        return None

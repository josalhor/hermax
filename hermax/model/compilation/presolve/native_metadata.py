"""Native semantic descriptors and trusted producer metadata."""

from ...expressions import (
    _ReifiableClauseGroup, _realized_group, _negated_formula, _snapshot_formula,
)


class SemanticGlobal(_ReifiableClauseGroup):
    """Trusted deferred global builder; opaque to arithmetic inference."""

    __slots__ = ("_posting_factory",)
    _semantic_native = True

    @classmethod
    def from_factory(cls, model, factory):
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


class SemanticAffineGlobal(SemanticGlobal):
    """An exact positive global with known unconditional affine consequences.

    Guarding, complementing or reifying it deliberately discards these
    consequences. The native builder remains responsible for enforcement.
    """

    __slots__ = ("_arithmetic_rows",)

    def __init__(self, model, positive, negative, rows):
        super().__init__(model, positive, negative)
        self._arithmetic_rows = tuple(rows)


class SemanticDistinct(SemanticGlobal):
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

_NEGATE = {"==": "!=", "!=": "==", "<=": ">", "<": ">=", ">=": "<", ">": "<="}


def plain_affine(comparison):
    """Only immutable plain integer operands and exact integral Boolean terms."""
    from ...variables import IntVar

    sides = (comparison._lhs, comparison._rhs)
    return (
        comparison._op in _NEGATE
        and any(side.int_terms for side in sides)
        and all(
            type(side.constant) is int
            and all(type(w) is int and type(x) is IntVar and not x._is_view
                    and x._model is comparison._model for w, x in side.int_terms)
            and all(type(t.coefficient) is int and t.literal._model is comparison._model
                    for t in side.terms)
            for side in sides
        )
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
            return comparison.only_if(~indicator)._compile_clauses() & inverse.only_if(indicator)._compile_clauses()

        super().__init__(comparison._model, positive, negative)

    def _pending_parts(self):
        if self._negative is not None and self._compiled is None:
            return self._parts
        return None

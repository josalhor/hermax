from __future__ import annotations
from bisect import bisect_left
from itertools import chain
import math
import warnings
from copy import copy
from dataclasses import dataclass
from operator import eq, ge, gt, le, lt, ne
from typing import Iterable, Optional, Sequence, TYPE_CHECKING, Any, cast
from hermax.utils import batcher_odd_even_unary_add_network
from hermax.internal._clause_storage import ClauseStorage as _ClauseStorage
from .compilation.boundary import clause_inspection


if TYPE_CHECKING:
    from .core import Model


def _normalize_dimacs_literal(value: object) -> int:
    """Validate one raw DIMACS literal at a public modeling boundary."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("DIMACS literals must be integers.")
    if value == 0:
        raise ValueError("DIMACS literals cannot be 0.")
    return int(value)


def _detection_error() -> TypeError:
    return TypeError("Conditions for only_if()/implies()/iff() must be a Literal.")


def _unsupported_comparison_error(lhs, rhs) -> TypeError:
    return TypeError(f"Unsupported {type(lhs).__name__} comparison with {type(rhs).__name__}.")


def _formula_comparison_error(lhs, rhs) -> TypeError:
    return TypeError(
        f"Cannot compare {type(lhs).__name__} with formula {type(rhs).__name__}. "
        "Flatten the formula with explicit auxiliary variables and clauses."
    )


def _nonlinear_error(lhs=None, rhs=None, op: str = "*") -> TypeError:
    def _label(obj) -> str:
        if obj is None:
            return "<?>"
        typ = type(obj).__name__
        name = getattr(obj, "name", None)
        if isinstance(name, str) and name:
            return f"<{typ}: {name}>"
        return f"<{typ}>"

    return TypeError(
        "Non-linear arithmetic requires an explicit Model operation. "
        f"Unsupported arithmetic: {_label(lhs)} {op} {_label(rhs)}. "
        "Only scalar*Literal and scalar*Int-like products are allowed with '*'. "
        "Use model.product(x, y) for variable products."
    )


def _ensure_model(model: "Model", *objs) -> None:
    for obj in objs:
        owner = getattr(obj, "_model", None)
        if owner is not None and owner is not model:
            raise ValueError("Variables belong to different models.")


def _ensure_same_model(*objs) -> Model | None:
    model: Model | None = None
    for obj in objs:
        if obj is None:
            continue
        try:
            m = obj._model
        except AttributeError:
            continue
        if m is None:
            continue
        if model is None:
            model = m
        elif m is not model:
            raise ValueError("Variables belong to different models.")
    return model


def _ensure_same_model_pair_fast(a, b) -> "Model":
    """Fast model identity check for hot binary internal call sites.

    This helper assumes both operands are model-bound objects exposing ``._model``.
    Use ``_ensure_same_model(...)`` when inputs may be optional/heterogeneous.
    """
    ma = a._model
    mb = b._model
    if ma is not mb:
        raise ValueError("Variables belong to different models.")
    return ma


def sum_expr(iterable, start=0):
    """Return a linear-time sum over Hermax expression items.

    This is a drop-in replacement for :func:`sum` in Hermax expression code:
    it supports empty iterables the same way as Python ``sum``, and avoids the
    repeated O(n^2) pattern. It's just a faster drop-in.

    Args:
        iterable: Items to accumulate.
        start: Initial value (default ``0``), matching Python ``sum``.

    Returns:
        A plain numeric value when no model-bound items are present; otherwise
        a :class:`PBExpr` bound to the inferred model.
    """

    def _item_model(item):
        if isinstance(item, Term):
            return item.literal._model
        return getattr(item, "_model", None)

    # Keep Python's numeric sum behavior until we encounter a model-bound item.
    model = _item_model(start)
    if model is None:
        numeric_total = start
        terms: list[Term] = []
        constant = 0
        int_terms: list[tuple[int, IntVar | _LazyIntExpr]] = []
    else:
        numeric_total = 0
        start_expr = PBExpr.from_item(start)
        terms = list(start_expr.terms)
        constant = start_expr.constant
        int_terms = list(start_expr.int_terms)

    for item in iterable:
        item_model = _item_model(item)
        if model is None and item_model is None:
            numeric_total = numeric_total + item
            continue

        item_expr = PBExpr.from_item(item)
        if model is None:
            model = item_model
            if model is None:
                raise TypeError(f"Unsupported item for sum_expr(): {type(item)!r}")
            # Numeric-only sums retain Python's numeric semantics, but
            # crossing into a PB expression requires an integer constant.
            # Do not let the trusted constructor truncate a float.
            constant = PBExpr.from_item(numeric_total).constant
            numeric_total = 0
        else:
            if item_model is not None and item_model is not model:
                raise ValueError("Variables belong to different models.")

        if item_expr.terms:
            terms.extend(item_expr.terms)
        constant = constant + item_expr.constant
        if item_expr.int_terms:
            int_terms.extend((int(c), v) for c, v in item_expr.int_terms if int(c) != 0)

    if model is None:
        return numeric_total
    return PBExpr._from_terms_trusted(
        model,
        PBExpr._collapse_terms(terms),
        constant,
        int_terms=int_terms,
        collapsed=True,
    )


def _no_truth_value(self):
    """Reject Python syntax that would silently discard part of a constraint."""
    raise TypeError(
        f"{type(self).__name__} has no truth value while modeling. Python's and, or, not, in "
        "and chained comparisons cannot build constraints. Post each constraint separately, "
        "or use &, |, ~, in_range() or is_in()."
    )


class ClauseGroup:
    """Model-relative enforcement clauses, stored in DIMACS form.

    A group can rely on model-owned literal definitions, variable domains
    and previously asserted structure. Post the group to its model, then
    export with model.to_cnf() or model.to_wcnf(). Raw enforcement rows
    are available for inspection, not as an independent SAT formula.
    """

    __slots__ = ("_model", "_clauses", "_amo_groups", "_eo_groups")

    _amo_groups: list[tuple[int, ...]]
    _eo_groups: list[tuple[int, ...]]

    __bool__ = _no_truth_value

    def __init__(
        self,
        model: "Model",
        clauses: "ClauseGroup | Sequence[Clause | Sequence[int]] | None" = None,
        *,
        amo_groups: Sequence[Sequence[int]] | None = None,
        eo_groups: Sequence[Sequence[int]] | None = None,
        reserve_aux_ids: bool = True,
    ):
        self._model = model
        if isinstance(clauses, ClauseGroup):
            _ensure_same_model_pair_fast(self, clauses)
            self._clauses = _ClauseStorage(clauses._enforcement_rows())
            if reserve_aux_ids:
                self._model._reserve_literal_ids_up_to(self._clauses.max_var)
        else:

            def normalized():
                for clause in clauses or ():
                    if isinstance(clause, Clause):
                        _ensure_same_model_pair_fast(self, clause)
                        yield clause.dimacs
                    else:
                        dims = tuple(_normalize_dimacs_literal(x) for x in clause)
                        if reserve_aux_ids and dims:
                            self._model._reserve_literal_ids_up_to(max(abs(x) for x in dims))
                        yield dims

            self._clauses = _ClauseStorage(normalized())
        self._amo_groups = self._freeze_groups(amo_groups)
        self._eo_groups = self._freeze_groups(eo_groups)

    @classmethod
    def _from_dimacs_trusted(
        cls,
        model: "Model",
        clauses: Iterable[Sequence[int]],
        *,
        amo_groups: Sequence[Sequence[int]] | None = None,
        eo_groups: Sequence[Sequence[int]] | None = None,
    ) -> "ClauseGroup":
        """Construct directly from validated DIMACS tuples.

        Caller must ensure each clause is a tuple of non-zero ints and that
        model variable ids are already reserved.
        """
        group = cls.__new__(cls)
        group._model = model
        group._clauses = _ClauseStorage(clauses)
        group._amo_groups = cls._freeze_groups(amo_groups)
        group._eo_groups = cls._freeze_groups(eo_groups)
        return group

    @staticmethod
    def _freeze_groups(groups: Sequence[Sequence[int]] | None) -> list[tuple[int, ...]]:
        # Private outer lists; immutable rows can be shared across snapshots.
        return list(map(tuple, groups)) if groups else []

    @staticmethod
    def _copy_groups(groups: Sequence[tuple[int, ...]]) -> list[tuple[int, ...]]:
        return list(groups)

    def _copy(self) -> "ClauseGroup":
        # Clause buffers and immutable fact rows are shared; wrappers are independent.
        return ClauseGroup._from_dimacs_trusted(
            self._model,
            self._clauses,
            amo_groups=self._amo_groups,
            eo_groups=self._eo_groups,
        )

    def _enforcement_rows(self):
        """Internal CNF fragment. Definitions remain owned by the model."""
        return self._clauses

    def __len__(self) -> int:
        return len(self._enforcement_rows())

    def is_empty(self) -> bool:
        return not self._enforcement_rows()

    def single_clause_or_none(self) -> "tuple[int, ...] | None":
        """Return the single enforcement row, if there is exactly one."""
        rows = self._enforcement_rows()
        return rows[0] if len(rows) == 1 else None

    @clause_inspection
    def iter_enforcement_dimacs(self):
        """Inspect enforcement rows, without model context or definitions."""
        return iter(self._enforcement_rows())

    def iter_dimacs(self):
        """Iterate enforcement rows; these may not form a complete encoding."""
        warnings.warn(
            "ClauseGroup is model-relative; its rows may omit required definitions "
            "or rely on existing model constraints. For complete CNF/WCNF, post "
            "the group and export the model. For inspection, use iter_enforcement_dimacs().",
            UserWarning,
            stacklevel=2,
        )
        return self.iter_enforcement_dimacs()

    __iter__ = iter_dimacs

    @clause_inspection
    def materialize_semantic(self) -> tuple["Clause", ...]:
        return tuple(Clause.from_dimacs(self._model, clause) for clause in self._enforcement_rows())

    def _combined_groups(self, other) -> tuple[list[Sequence[int]], list[Sequence[int]]]:
        amo_groups = self._copy_groups(self._amo_groups)
        eo_groups = self._copy_groups(self._eo_groups)
        if isinstance(other, ClauseGroup):
            amo_groups.extend(self._copy_groups(other._amo_groups))
            eo_groups.extend(self._copy_groups(other._eo_groups))
        return amo_groups, eo_groups

    def only_if(self, condition: "Literal") -> "ClauseGroup":
        """Return a new clause group gated by one literal."""
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        gate = -self._model._lit_to_dimacs(condition)
        return ClauseGroup._from_dimacs_trusted(self._model, self._clauses.with_literal(gate))

    def implies(self, target):
        """Reject ClauseGroup-as-condition usage in this modeling API."""
        raise _detection_error()

    def iff(self, indicator: "Literal") -> _ReifiableClauseGroup:
        """Reify the conjunction of the clauses in this group.

        The reverse direction chooses a clause to falsify.  The group is
        treated as a CNF over all its literals, including any auxiliary ones.
        """
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)

        source = _snapshot_formula(self)

        def build() -> ClauseGroup:
            clauses = tuple(source._enforcement_rows())
            flag = self._model._lit_to_dimacs(indicator)
            if any(not clause for clause in clauses):
                return ClauseGroup._from_dimacs_trusted(self._model, ((-flag,),))
            if len(clauses) == 1:
                clause = clauses[0]
                return ClauseGroup._from_dimacs_trusted(
                    self._model, ((*clause, -flag), *((-lit, flag) for lit in clause))
                )
            result = [(*clause, -flag) for clause in clauses]
            witnesses = []
            for clause in clauses:
                if len(clause) == 1:
                    witnesses.append(-clause[0])
                    continue
                witness = self._model._lit_to_dimacs(self._model.bool())
                witnesses.append(witness)
                result.extend((-witness, -lit) for lit in clause)
            result.append((flag, *witnesses))
            return ClauseGroup._from_dimacs_trusted(self._model, result)

        result = _ReifiableClauseGroup(
            self._model, build, lambda: source.iff(~indicator)._realize()
        )
        result._semantic_deferred = _requires_deferred_dependencies(source, indicator)
        return result

    def __and__(self, other):
        if isinstance(other, _Reifiable):
            return _semantic_and(self, other)
        if isinstance(other, DeferredClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            # A pending deferred group intentionally has no clauses yet.
            # Preserve its builder rather than merging that empty storage.
            left, right = map(_snapshot_formula, (self, other))
            return DeferredClauseGroup(
                self._model,
                lambda: left & right._realize(),
                semantic_deferred=_requires_deferred_dependencies(left, right),
            )
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup._from_dimacs_trusted(
                self._model,
                self._clauses + _ClauseStorage(((self._model._lit_to_dimacs(other),),)),
                amo_groups=self._copy_groups(self._amo_groups),
                eo_groups=self._copy_groups(self._eo_groups),
            )
        if isinstance(other, Clause):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup._from_dimacs_trusted(
                self._model,
                self._clauses + _ClauseStorage((other.dimacs,)),
                amo_groups=self._copy_groups(self._amo_groups),
                eo_groups=self._copy_groups(self._eo_groups),
            )
        if isinstance(other, ClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            amo_groups, eo_groups = self._combined_groups(other)
            return ClauseGroup._from_dimacs_trusted(
                self._model,
                self._clauses + other._clauses,
                amo_groups=amo_groups,
                eo_groups=eo_groups,
            )
        raise TypeError("AND only supports Literal, Clause, or ClauseGroup operands.")

    def __iand__(self, other):
        # Immutable-by-operator contract: `x &= y` returns a new ClauseGroup.
        return self.__and__(other)

    def extend(self, other, *, inplace: bool = False) -> "ClauseGroup":
        """Append/merge clauses into this clause group when ``inplace=True``.

        Supported inputs:
            ``Literal``, ``Clause``, or ``ClauseGroup``.

        Warning:
            Mutation requires ``inplace=True``. Prefer ``group & x`` (or
            ``group &= x`` with rebinding) for immutable operator behavior.
        """
        if not inplace:
            raise TypeError(
                "ClauseGroup.extend() requires keyword argument inplace=True to mutate."
            )
        if isinstance(other, DeferredClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            # In-place mutation has no wrapper object through which to retain
            # deferred work, so materialize the supplied constraint now.
            with self._model._compilation_context():
                other = _realized_group(other)
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            self._clauses.append((self._model._lit_to_dimacs(other),))
            return self
        if isinstance(other, Clause):
            _ensure_same_model_pair_fast(self, other)
            self._clauses.append(other.dimacs)
            return self
        if isinstance(other, ClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            self._clauses.extend(other._clauses)
            self._amo_groups.extend(other._amo_groups)
            self._eo_groups.extend(other._eo_groups)
            return self
        raise TypeError(
            "ClauseGroup.extend() only supports Literal, Clause, or ClauseGroup operands."
        )

    def __repr__(self) -> str:
        return f"ClauseGroup(n={len(self._clauses)})"


class DeferredClauseGroup(ClauseGroup):
    """Clause-group shaped wrapper that compiles only when consumed.

    Constructing a derived constraint does not run its builder. Symbolic
    integer constraints are normally lowered at a compilation boundary;
    explicit inspection and eager mode may realize them earlier.
    """

    __slots__ = ("_builder", "_compiled", "_semantic_deferred")
    _semantic_native = False

    def __init__(self, model: "Model", builder, *, semantic_deferred=False):
        self._model = model
        self._clauses = _ClauseStorage()
        self._amo_groups = []
        self._eo_groups = []
        self._builder = builder
        self._compiled: ClauseGroup | None = None
        self._semantic_deferred = semantic_deferred or self._semantic_native

    def _realize(self) -> ClauseGroup:
        if self._compiled is None:
            if self._semantic_deferred:
                self._model._require_compilation("native constraint realization")
            group = self._builder()
            if not isinstance(group, ClauseGroup):
                raise TypeError("DeferredClauseGroup builder must return ClauseGroup.")
            # Prepare metadata before publishing the successful result.
            # Keep the builder on failure so a subsequent realization can retry.
            amo = self._copy_groups(group._amo_groups)
            eo = self._copy_groups(group._eo_groups)
            self._clauses = group._clauses
            self._amo_groups = amo
            self._eo_groups = eo
            self._compiled = group
            self._builder = None
        return self._compiled

    def _enforcement_rows(self):
        return self._realize()._enforcement_rows()

    def only_if(self, condition: "Literal") -> "ClauseGroup":
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        source = _snapshot_formula(self)
        return DeferredClauseGroup(
            self._model,
            lambda: source._realize().only_if(condition),
            semantic_deferred=_requires_deferred_dependencies(source, condition),
        )

    def implies(self, target):
        raise _detection_error()

    def __and__(self, other):
        if isinstance(other, _Reifiable):
            return _semantic_and(self, other)
        if isinstance(other, (Literal, Clause, ClauseGroup, DeferredClauseGroup)):
            _ensure_same_model_pair_fast(self, other)
            source = _snapshot_formula(self)
            operand = _snapshot_formula(other)
            if isinstance(operand, DeferredClauseGroup):
                return DeferredClauseGroup(
                    self._model,
                    lambda: source._realize() & operand._realize(),
                    semantic_deferred=_requires_deferred_dependencies(source, operand),
                )
            return DeferredClauseGroup(
                self._model,
                lambda: source._realize() & operand,
                semantic_deferred=_requires_deferred_dependencies(source, operand),
            )
        return NotImplemented

    def __iand__(self, other):
        return self.__and__(other)

    @clause_inspection
    def extend(self, other, *, inplace: bool = False) -> "ClauseGroup":
        if not inplace:
            raise TypeError(
                "ClauseGroup.extend() requires keyword argument inplace=True to mutate."
            )
        group = _realized_group(self)._copy()
        group.extend(other, inplace=True)
        self._compiled = group
        self._clauses = group._clauses
        self._amo_groups = group._amo_groups
        self._eo_groups = group._eo_groups
        return self

    def __repr__(self) -> str:
        if self._compiled is None:
            return "DeferredClauseGroup(<pending>)"
        return repr(self._compiled)


def _deferred_constant_constraint(model: "Model", value: bool) -> DeferredClauseGroup:
    """Return a lazily materialized Boolean constant formula.

    Keeping constants as clause groups avoids allocating the model's internal
    ``__true``/``__false`` literals for a comparison that may never be added.
    In particular, gating false realizes directly as the negated gate.
    """

    def constant_group(truth: bool) -> ClauseGroup:
        return ClauseGroup(model, [] if truth else [Clause(model, [])])

    return _ReifiableClauseGroup(
        model, lambda: constant_group(value), lambda: constant_group(not value)
    )


class _Reifiable:
    """Implication and equivalence for constraints with a known negation."""

    __slots__ = ()

    def _validate_reification(self) -> None:
        """Check semantic negation metadata without invoking an encoder."""

    def _negated(self) -> ClauseGroup:
        raise NotImplementedError

    def __invert__(self):
        """Complement the relation using its semantic negative encoder."""
        self._validate_reification()
        source = _snapshot_formula(self)
        return _semantic_group(source, source._negated, lambda: _realized_group(source))

    def __and__(self, other):
        if not isinstance(other, (Literal, Clause, ClauseGroup)):
            return NotImplemented
        return _semantic_and(self, other)

    def only_if(self, condition: "Literal") -> ClauseGroup:
        """Gate the constraint while retaining its semantic negation."""
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        # Both polarities must refer to the same immutable snapshot, even
        # if the caller subsequently extends the original relation.
        source = _snapshot_formula(self)
        positive = super(_Reifiable, source).only_if(condition)
        return _semantic_group(
            source,
            lambda: positive,
            lambda: source._negated() & condition,
            condition,
        )

    def implies(self, target: "Literal") -> ClauseGroup:
        """Return ``self -> target``, where target is a Boolean literal."""
        if not isinstance(target, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, target)
        self._validate_reification()
        source = _snapshot_formula(self)
        return _semantic_group(
            source,
            lambda: source._negated().only_if(~target),
            lambda: _realized_group(source) & ~target,
            target,
        )

    def iff(self, indicator: "Literal") -> _ReifiableClauseGroup:
        """Return ``indicator <-> self`` without posting it to the model."""
        self._validate_reification()
        return self.only_if(indicator) & self.implies(indicator)


class _ReifiableClauseGroup(_Reifiable, DeferredClauseGroup):
    """A lazy constraint with separate positive and negative encodings."""

    __slots__ = ("_negative", "_iff_builder")

    def __init__(self, model: "Model", positive_builder, negative_builder, *, iff_builder=None):
        super().__init__(model, positive_builder)
        self._iff_builder = iff_builder
        self._negative: DeferredClauseGroup | None = DeferredClauseGroup(
            model, negative_builder, semantic_deferred=self._semantic_deferred
        )

    def iff(self, indicator: "Literal") -> _ReifiableClauseGroup:
        self._validate_reification()
        build = self._iff_builder
        if build is None:
            return super().iff(indicator)
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)
        # Exact definitions can serve both directions without duplicating
        # the positive encoding. Negating equivalence flips the indicator.
        return _semantic_group(
            self,
            lambda: _realized_group(build(indicator)),
            lambda: _realized_group(build(~indicator)),
            indicator,
        )

    def _validate_reification(self) -> None:
        if self._negative is None:
            raise TypeError("Cannot use .iff() or .implies() after in-place extension.")

    def _negated(self) -> ClauseGroup:
        self._validate_reification()
        if self._negative._compiled is None and self._semantic_deferred:
            self._model._require_compilation("native constraint negation")
        return self._negative._realize()

    def _posting_parts(self):
        return None

    def extend(self, other, *, inplace: bool = False) -> ClauseGroup:
        super().extend(other, inplace=inplace)
        # The original negation no longer describes the extended conjunction.
        self._negative = self._iff_builder = None
        return self


class _BooleanComposition(_ReifiableClauseGroup):
    """A composed constraint that requires explicit iff() reification."""

    __slots__ = ()


class _ConjoinedClauseGroup(_ReifiableClauseGroup):
    """A conjunction whose operands can be traversed before compilation."""

    __slots__ = ("_operands",)

    def __init__(self, model, operands, positive_builder, negative_builder):
        super().__init__(model, positive_builder, negative_builder)
        self._operands = operands


class _ExplicitConjoinedClauseGroup(_ConjoinedClauseGroup, _BooleanComposition):
    __slots__ = ()


def _cached_formula(formula):
    """Follow already-published encodings without invoking any builder."""
    while (
        isinstance(formula, (DeferredClauseGroup, PBConstraint)) and formula._compiled is not None
    ):
        formula = formula._compiled
    return formula


def _requires_semantic_barrier(formula):
    """A pending native descriptor can introduce integers even in a compiled model."""
    formula = _cached_formula(formula)
    if isinstance(formula, PBConstraint):
        return formula._compiled is None and bool(formula._lhs.int_terms or formula._rhs.int_terms)
    return (
        isinstance(formula, DeferredClauseGroup)
        and formula._compiled is None
        and formula._semantic_deferred
    )


def _requires_deferred_dependencies(*formulas):
    """Detect semantic work hidden behind Boolean operands of a builder.

    Do not call this from the definition registry's graph walk: that walk
    already follows raw clauses, and recursive dependency tests could cycle.
    Raw rows are read without invoking builders or physical inspection.
    """
    streams = {}
    for formula in formulas:
        formula = _cached_formula(formula)
        if _requires_semantic_barrier(formula):
            return True
        if isinstance(formula, PBConstraint):
            ids = chain(
                (t.literal.id for side in (formula._lhs, formula._rhs) for t in side.terms),
                (lit.id for lit in formula._conditions),
            )
        elif isinstance(formula, Literal):
            ids = (formula.id,)
        elif isinstance(formula, Clause):
            ids = formula.dimacs
        elif isinstance(formula, ClauseGroup):
            ids = (d for row in formula._clauses for d in row)
        else:
            continue
        definitions = formula._model._definitions
        if definitions.has_semantic_definitions and len(definitions.pending) != len(
            definitions.realized
        ):
            streams.setdefault(definitions, []).append(ids)
    # One traversal per model, not per operand: many operands can reach the
    # same large shared definition. No builders are evaluated by this scan.
    return any(
        definitions.requires_compilation(chain.from_iterable(ids))
        for definitions, ids in streams.items()
    )


def _requires_native_reification(formula):
    return (
        isinstance(formula, IntRelation)
        or (isinstance(formula, DeferredClauseGroup) and formula._semantic_deferred)
        or _requires_semantic_barrier(formula)
    )


def _semantic_group(source, positive, negative, *dependencies):
    group_type = (
        _BooleanComposition if isinstance(source, _BooleanComposition) else _ReifiableClauseGroup
    )
    result = group_type(source._model, positive, negative)
    # A cached positive encoding does not imply its complement is compiled.
    result._semantic_deferred = _requires_native_reification(
        source
    ) or _requires_deferred_dependencies(source, *dependencies)
    return result


def _realized_group(formula):
    group = formula._model._as_clausegroup(formula)
    while isinstance(group, DeferredClauseGroup):
        group = group._realize()
    return group


def _negated_formula(formula):
    if isinstance(formula, _Reifiable):
        return formula._negated()
    if isinstance(formula, Literal):
        return formula._model._as_clausegroup(~formula)
    if isinstance(formula, Clause):
        return ClauseGroup(
            formula._model, [Clause(formula._model, [~lit]) for lit in formula.literals]
        )
    value = formula._model.bool()
    return formula.iff(value) & ~value


def _snapshot_formula(formula):
    """Capture formula operands without forcing deferred CNF generation."""
    if isinstance(formula, Clause):
        return Clause._from_dimacs_trusted(formula._model, formula.dimacs)
    if type(formula) is ClauseGroup:
        return formula._copy()
    if isinstance(formula, (DeferredClauseGroup, IntRelation)):
        return copy(formula)
    return formula


def _semantic_and(left, right) -> _ReifiableClauseGroup:
    """Conjoin formulas while retaining their semantic negations."""
    model = _ensure_same_model_pair_fast(left, right)
    left, right = map(_snapshot_formula, (left, right))
    operands = (left, right)

    def leaves(*, negated=False):
        stack = list(reversed(operands))
        while stack:
            formula = stack.pop()
            if isinstance(formula, _ConjoinedClauseGroup):
                # A materialized subtree can outlive mutations to its inputs.
                source = formula._negative if negated else formula
                if source is not None and source._compiled is None:
                    stack.extend(reversed(formula._operands))
                    continue
            yield formula

    def positive():
        clauses = _ClauseStorage()
        amo, eo = [], []
        for formula in leaves():
            group = _realized_group(formula)
            clauses.extend(group._clauses)
            amo.extend(group._copy_groups(group._amo_groups))
            eo.extend(group._copy_groups(group._eo_groups))
        return ClauseGroup._from_dimacs_trusted(model, clauses, amo_groups=amo, eo_groups=eo)

    def negative():
        formulas = list(leaves(negated=True))
        if len(formulas) == 2:
            selector = model.bool()
            return _negated_formula(left).only_if(selector) & _negated_formula(right).only_if(
                ~selector
            )
        clauses = _ClauseStorage()
        witnesses = []
        for formula in formulas:
            witness = model.bool()
            witnesses.append(witness.id)
            group = _realized_group(_negated_formula(formula).only_if(witness))
            clauses.extend(group._clauses)
        clauses.append(witnesses)
        return ClauseGroup._from_dimacs_trusted(model, clauses)

    group_type = (
        _ExplicitConjoinedClauseGroup
        if isinstance(left, _BooleanComposition) or isinstance(right, _BooleanComposition)
        else _ConjoinedClauseGroup
    )
    result = group_type(model, operands, positive, negative)
    result._semantic_deferred = any(
        map(_requires_native_reification, operands)
    ) or _requires_deferred_dependencies(*operands)
    return result


class IntRelation(_Reifiable, ClauseGroup):
    """ClauseGroup with relation metadata for full Boolean reification.

    This represents a normalized integer relation of the form:
    ``lhs + offset OP rhs`` where ``OP`` is a supported comparison.
    """

    __slots__ = ("lhs", "rhs", "op", "offset", "_reification_valid")

    def __init__(
        self,
        model: "Model",
        clauses: "ClauseGroup | Sequence[Clause | Sequence[int]]",
        lhs: "IntVar",
        rhs: "IntVar",
        op: str,
        offset: int = 0,
    ):
        super().__init__(model, clauses)
        self.lhs = lhs
        self.rhs = rhs
        self.op = op
        self.offset = int(offset)
        self._reification_valid = True

    def extend(self, other, *, inplace: bool = False) -> ClauseGroup:
        if inplace:
            self._clauses = _ClauseStorage(self._clauses)
            self._amo_groups = self._copy_groups(self._amo_groups)
            self._eo_groups = self._copy_groups(self._eo_groups)
        super().extend(other, inplace=inplace)
        self._reification_valid = False
        return self

    def _validate_reification(self) -> None:
        if not self._reification_valid:
            raise TypeError("Cannot use .iff() or .implies() after in-place extension.")

    def _negated(self) -> ClauseGroup:
        self._validate_reification()
        if self.op == "<=":
            return self.lhs._relop_intvar(self.rhs, ">", self.offset)  # type: ignore[return-value]
        if self.op == "<":
            return self.lhs._relop_intvar(self.rhs, ">=", self.offset)  # type: ignore[return-value]
        if self.op == ">=":
            return self.lhs._relop_intvar(self.rhs, "<", self.offset)  # type: ignore[return-value]
        if self.op == ">":
            return self.lhs._relop_intvar(self.rhs, "<=", self.offset)  # type: ignore[return-value]
        if self.op == "==":
            return self.lhs._relop_intvar(self.rhs, "!=", self.offset)  # type: ignore[return-value]
        if self.op == "!=":
            return self.lhs == self.rhs
        raise ValueError(f"Unsupported relation operator {self.op!r}")

    def reify(self, indicator: "Literal") -> ClauseGroup:
        """Compatibility alias for :meth:`iff`."""
        return self.iff(indicator)


class Clause:
    """Single CNF clause (disjunction of literals)."""

    __slots__ = ("_model", "_dimacs", "_literals_cache")

    __bool__ = _no_truth_value

    def __init__(self, model: "Model", literals: Sequence["Literal"]):
        self._model = model
        dims: list[int] = []
        for lit in literals:
            if not isinstance(lit, Literal):
                raise TypeError("Clause expects Literal operands.")
            _ensure_same_model_pair_fast(self, lit)
            dims.append(model._lit_to_dimacs(lit))
        self._dimacs: tuple[int, ...] | list[int] = tuple(int(x) for x in dims)
        self._literals_cache: list[Literal] | None = list(literals)

    @classmethod
    def from_dimacs(cls, model: "Model", ints: Sequence[int]) -> "Clause":
        dimacs = tuple(_normalize_dimacs_literal(x) for x in ints)
        max_var = 0
        for x in dimacs:
            max_var = max(max_var, abs(x))
        model._reserve_literal_ids_up_to(max_var)
        return cls._from_dimacs_trusted(model, dimacs)

    @classmethod
    def _from_dimacs_trusted(
        cls,
        model: "Model",
        dimacs: tuple[int, ...],
        *,
        literals_cache: list["Literal"] | None = None,
    ) -> "Clause":
        clause = cls.__new__(cls)
        clause._model = model
        clause._dimacs = dimacs if isinstance(dimacs, tuple) else tuple(int(x) for x in dimacs)
        clause._literals_cache = literals_cache
        return clause

    def _ensure_mutable_dimacs(self) -> list[int]:
        if isinstance(self._dimacs, list):
            return self._dimacs
        mutable = list(self._dimacs)
        self._dimacs = mutable
        return mutable

    @property
    def literals(self) -> list["Literal"]:
        cache = self._literals_cache
        if cache is None:
            cache = [self._model._dimacs_to_lit(int(x)) for x in self._dimacs]
            self._literals_cache = cache
        return list(cache)

    @property
    def dimacs(self) -> tuple[int, ...]:
        if isinstance(self._dimacs, tuple):
            return self._dimacs
        return tuple(self._dimacs)

    @classmethod
    def from_iterable(cls, literals: Iterable["Literal"]) -> "Clause":
        """Build a clause from an iterable of literals.

        Raises:
            ValueError: If the iterable is empty.
            ValueError: If literals belong to different models.
        """
        lits = list(literals)
        if not lits:
            raise ValueError("Clause.from_iterable requires at least one literal")
        model = cast("Model", _ensure_same_model(*lits))
        return cls(model, lits)

    def __or__(self, other):
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            return Clause._from_dimacs_trusted(
                self._model, (*self._dimacs, self._model._lit_to_dimacs(other))
            )
        raise TypeError("Clause OR only supports Literal operands.")

    def __ior__(self, other):
        # Immutable-by-operator contract: `x |= y` returns a new Clause.
        return self.__or__(other)

    def append(self, literal: "Literal", *, inplace: bool = False) -> "Clause":
        """Append a literal to this clause when ``inplace=True``.

        Warning:
            Mutation requires ``inplace=True``. Prefer ``clause | lit`` (or
            ``clause |= lit`` with rebinding) for immutable operator behavior.
        """
        if not inplace:
            raise TypeError("Clause.append() requires keyword argument inplace=True to mutate.")
        if not isinstance(literal, Literal):
            raise TypeError("Clause.append() expects a Literal.")
        _ensure_same_model_pair_fast(self, literal)
        dim = self._model._lit_to_dimacs(literal)
        self._ensure_mutable_dimacs().append(dim)
        if self._literals_cache is not None:
            self._literals_cache.append(literal)
        return self

    def __invert__(self):
        raise TypeError(
            "Cannot directly negate a Clause. Negate literals individually to maintain strict CNF."
        )

    def __and__(self, other):
        if isinstance(other, _Reifiable):
            return _semantic_and(self, other)
        if isinstance(other, DeferredClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            # See ClauseGroup.__and__: retain pending deferred work.
            left, right = map(_snapshot_formula, (self, other))
            return DeferredClauseGroup(
                self._model,
                lambda: left & right._realize(),
                semantic_deferred=_requires_deferred_dependencies(left, right),
            )
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup._from_dimacs_trusted(
                self._model,
                (self._dimacs, (self._model._lit_to_dimacs(other),)),
            )
        if isinstance(other, Clause):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup._from_dimacs_trusted(self._model, (self._dimacs, other.dimacs))
        if isinstance(other, ClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup._from_dimacs_trusted(
                self._model,
                _ClauseStorage((self._dimacs,)) + other._clauses,
                amo_groups=ClauseGroup._copy_groups(other._amo_groups),
                eo_groups=ClauseGroup._copy_groups(other._eo_groups),
            )
        raise TypeError("AND only supports Literal, Clause, or ClauseGroup operands.")

    def only_if(self, condition: "Literal") -> "Clause":
        """Return a gated clause enforcing this clause only when ``condition`` is true.

        Meaning: ``condition -> clause``.
        """
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        return Clause._from_dimacs_trusted(
            self._model, (*self._dimacs, self._model._lit_to_dimacs(~condition))
        )

    def implies(self, target):
        """Return CNF encoding of ``self -> target``.

        Clause implication is distributed over source literals:
        ``(a | b) -> X`` becomes ``(a -> X) & (b -> X)``.
        """
        if isinstance(target, (PBConstraint, _Reifiable)):
            _ensure_same_model_pair_fast(self, target)
            source = _snapshot_formula(self)
            target = _snapshot_formula(target)

            def positive() -> ClauseGroup:
                result = ClauseGroup(self._model, [])
                for lit in source.literals:
                    gated = target.only_if(lit)
                    group = gated._compile_clauses() if isinstance(gated, PBConstraint) else gated
                    result.extend(_realized_group(group), inplace=True)
                return result

            def negative() -> ClauseGroup:
                value = self._model.bool()
                return target.iff(value) & ~value & source

            result = _ReifiableClauseGroup(self._model, positive, negative)
            result._semantic_deferred = _requires_deferred_dependencies(source, target)
            return result
        # (a | b) -> X  == (a -> X) & (b -> X)
        parts: list[Clause] = []
        for lit in self.literals:
            out = lit.implies(target)
            if isinstance(out, Clause):
                parts.append(out)
            elif isinstance(out, ClauseGroup):
                parts.extend(out._enforcement_rows())
            elif isinstance(out, PBConstraint):
                parts.extend(out._compile_clauses()._enforcement_rows())
            else:
                raise TypeError("Unsupported implication target.")
        return ClauseGroup(self._model, parts)

    def iff(self, indicator: "Literal") -> "ClauseGroup":
        """Return clauses enforcing ``indicator <-> self``."""
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)
        flag = self._model._lit_to_dimacs(indicator)
        return ClauseGroup._from_dimacs_trusted(
            self._model,
            ((*self._dimacs, -flag), *((-lit, flag) for lit in self._dimacs)),
        )

    def __repr__(self) -> str:
        return f"Clause({self.literals!r})"


class Literal:
    """Boolean literal bound to a :class:`Model` variable id and polarity."""

    __slots__ = ("_model", "id", "name", "polarity", "_neg")
    __hash__ = object.__hash__

    __bool__ = _no_truth_value

    def __init__(self, model: "Model", id_: int, name: str, polarity: bool = True):
        self._model = model
        self.id = id_
        self.name = name
        self.polarity = polarity
        self._neg: Optional["Literal"] = None

    def _link_negation(self, other: "Literal") -> None:
        self._neg = other

    def __invert__(self) -> "Literal":
        # Negation objects are created in pairs by Model.
        return (
            self._neg
            if self._neg is not None
            else Literal(self._model, self.id, self.name, not self.polarity)
        )

    def __or__(self, other):
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            return Clause(self._model, [self, other])
        if isinstance(other, Clause):
            return other.__or__(self)
        if isinstance(other, PBConstraint):
            return other.__or__(self)
        raise TypeError("OR only supports Literal or Clause.")

    def __and__(self, other):
        if isinstance(other, _Reifiable):
            return _semantic_and(self, other)
        if isinstance(other, Literal):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup(
                self._model,
                [Clause(self._model, [self]), Clause(self._model, [other])],
            )
        if isinstance(other, Clause):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup(self._model, [Clause(self._model, [self]), other])
        if isinstance(other, DeferredClauseGroup):
            return other.__and__(self)
        if isinstance(other, ClauseGroup):
            _ensure_same_model_pair_fast(self, other)
            return ClauseGroup(
                self._model, [Clause(self._model, [self]), *other._enforcement_rows()]
            )
        raise TypeError("AND only supports Literal operands.")

    def _constant_boolean_comparison(self, op: str, other):
        if not isinstance(other, int) or isinstance(other, bool) or other in (0, 1):
            return None
        return _deferred_constant_constraint(
            self._model,
            {
                "==": False,
                "!=": True,
            }[op],
        )

    def _finalize_pb_comparison(self, op: str, other):
        result = _compare_pb_operands(self, op, other)
        if result is NotImplemented:
            raise _unsupported_comparison_error(self, other)
        return result

    def __le__(self, other):
        return self._finalize_pb_comparison("<=", other)

    def __lt__(self, other):
        return self._finalize_pb_comparison("<", other)

    def __ge__(self, other):
        return self._finalize_pb_comparison(">=", other)

    def __gt__(self, other):
        return self._finalize_pb_comparison(">", other)

    def __eq__(self, other):  # type: ignore[override]
        if isinstance(other, _BooleanComposition):
            raise _formula_comparison_error(self, other)
        if isinstance(other, _Reifiable):
            _ensure_same_model_pair_fast(self, other)
            return other.iff(self)
        if isinstance(other, Literal):
            if self is other:
                return True
            _ensure_same_model_pair_fast(self, other)
            # Boolean equivalence: (self -> other) & (other -> self)
            return ClauseGroup(
                self._model,
                [
                    Clause(self._model, [~self, other]),
                    Clause(self._model, [~other, self]),
                ],
            )
        if isinstance(other, (Clause, ClauseGroup, DeferredClauseGroup, PBConstraint)):
            raise _formula_comparison_error(self, other)
        constant = self._constant_boolean_comparison("==", other)
        if constant is not None:
            return constant
        return self._finalize_pb_comparison("==", other)

    def __ne__(self, other):  # type: ignore[override]
        if isinstance(other, _BooleanComposition):
            raise _formula_comparison_error(self, other)
        if isinstance(other, _Reifiable):
            _ensure_same_model_pair_fast(self, other)
            return other.iff(~self)
        if isinstance(other, Literal):
            raise _formula_comparison_error(self, other)
        if isinstance(other, (Clause, ClauseGroup, DeferredClauseGroup, PBConstraint)):
            raise _formula_comparison_error(self, other)
        constant = self._constant_boolean_comparison("!=", other)
        if constant is not None:
            return constant
        return self._finalize_pb_comparison("!=", other)

    def __mul__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, other)
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return Term(other, self)
        raise TypeError("Only numeric (int/float) * literal multiplication is allowed.")

    def __rmul__(self, other):
        return self.__mul__(other)

    def __abs__(self):
        return AbsExpr(self)

    def __add__(self, other):
        return PBExpr.from_item(self).__add__(other)

    def __radd__(self, other):
        return PBExpr.from_item(other).__add__(self)

    def __sub__(self, other):
        return PBExpr.from_item(self).__sub__(other)

    def __rsub__(self, other):
        return PBExpr.from_item(other).__sub__(self)

    def only_if(self, condition: "Literal") -> Clause:
        """Return a gated unit clause enforcing this literal only if ``condition`` is true."""
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        return Clause(self._model, [self, ~condition])

    def iff(self, indicator: "Literal") -> ClauseGroup:
        """Return clauses enforcing ``indicator <-> self``."""
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)
        lit = self._model._lit_to_dimacs(self)
        flag = self._model._lit_to_dimacs(indicator)
        return ClauseGroup._from_dimacs_trusted(self._model, ((-lit, flag), (-flag, lit)))

    def implies(self, target):
        """Return encoding of ``self -> target``.

        Supported targets include ``Literal``, ``Clause``, ``ClauseGroup``, and
        lazy :class:`PBConstraint`.
        """
        # source -> target  <=>  target.only_if(source)
        if isinstance(target, Literal):
            _ensure_same_model_pair_fast(self, target)
            return target.only_if(self)
        if isinstance(target, Clause):
            _ensure_same_model_pair_fast(self, target)
            return target.only_if(self)
        if isinstance(target, ClauseGroup):
            _ensure_same_model_pair_fast(self, target)
            return target.only_if(self)
        if isinstance(target, PBConstraint):
            _ensure_same_model_pair_fast(self, target)
            return target.only_if(self)
        raise TypeError("Unsupported implication target.")

    def __repr__(self) -> str:
        sign = "" if self.polarity else "~"
        return f"{sign}{self.name}"


class _PredicateLiteral(Literal):
    """A helper whose value can also be evaluated from its source variables."""

    __slots__ = ("_evaluate",)

    def __init__(self, model, id_, name, polarity, evaluate):
        super().__init__(model, id_, name, polarity)
        self._evaluate = evaluate


class _PBComparable:
    """Comparison operators shared by numeric PB-compatible expressions."""

    __slots__ = ()

    __bool__ = _no_truth_value

    def __abs__(self):
        if isinstance(self, PBExpr) and self._model is None:
            from .globals.nonlinear import expression_bounds

            expression_bounds(self)
            return abs(self.constant)
        return AbsExpr(self)

    def _finalize_compare(self, op: str, rhs) -> "ClauseGroup":
        result = _compare_pb_operands(self, op, rhs)
        if result is NotImplemented:
            raise TypeError(f"Unsupported PB comparison operand: {type(rhs)!r}")
        return result

    def __le__(self, rhs):
        return self._finalize_compare("<=", rhs)

    def __lt__(self, rhs):
        return self._finalize_compare("<", rhs)

    def __ge__(self, rhs):
        return self._finalize_compare(">=", rhs)

    def __gt__(self, rhs):
        return self._finalize_compare(">", rhs)

    def __eq__(self, rhs):  # type: ignore[override]
        result = _compare_pb_operands(self, "==", rhs)
        if result is NotImplemented:
            raise _unsupported_comparison_error(self, rhs)
        return result

    def __ne__(self, rhs):  # type: ignore[override]
        result = _compare_pb_operands(self, "!=", rhs)
        if result is NotImplemented:
            raise _unsupported_comparison_error(self, rhs)
        return result


@dataclass(frozen=True)
class Term(_PBComparable):
    """Weighted literal term used inside :class:`PBExpr`."""

    coefficient: int | float
    literal: Literal

    def __post_init__(self):
        if isinstance(self.coefficient, bool) or not isinstance(self.coefficient, (int, float)):
            raise TypeError("Term coefficient must be int or float")
        if not isinstance(self.literal, Literal):
            raise TypeError("Term literal must be Literal")

    @classmethod
    def _unsafe_new(cls, coefficient: int | float, literal: Literal) -> "Term":
        """Internal fast constructor that skips runtime validation."""
        obj = object.__new__(cls)
        object.__setattr__(obj, "coefficient", coefficient)
        object.__setattr__(obj, "literal", literal)
        return obj

    def __mul__(self, other):
        raise _nonlinear_error(self, other)

    def __rmul__(self, other):
        raise _nonlinear_error(other, self)

    def __add__(self, other):
        return PBExpr.from_item(self).__add__(other)

    def __radd__(self, other):
        return PBExpr.from_item(other).__add__(self)

    def __sub__(self, other):
        return PBExpr.from_item(self).__sub__(other)

    def __rsub__(self, other):
        return PBExpr.from_item(other).__sub__(self)

    def __iadd__(self, other):
        # Immutable-by-operator contract: `x += y` returns a new PBExpr.
        return PBExpr.from_item(self).__add__(other)

    def __isub__(self, other):
        # Immutable-by-operator contract: `x -= y` returns a new PBExpr.
        return PBExpr.from_item(self).__sub__(other)

    # Keep dataclass from generating structural equality.
    __eq__ = _PBComparable.__eq__
    __ne__ = _PBComparable.__ne__


class _LazyIntExpr(_PBComparable):
    """Lazy derived integer expression that materializes through ``Model`` on demand."""

    __slots__ = ("_model", "_realized")

    def __init__(self, model: "Model"):
        self._model = model
        self._realized: IntVar | None = None

    def _realize(self) -> "IntVar":
        raise NotImplementedError

    def _as_pbexpr(self) -> "PBExpr":
        return PBExpr.from_item(self)

    def __mul__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, other)
        if isinstance(other, int) and not isinstance(other, bool):
            return PBExpr(self._model, [], 0, int_terms=[(other, self)])
        raise TypeError("Only integer scaling is supported for Int-like expressions")

    def __rmul__(self, other):
        return self.__mul__(other)

    def __neg__(self):
        return -1 * self

    def __add__(self, other):
        return self._as_pbexpr().__add__(other)

    def __radd__(self, other):
        return PBExpr.from_item(other).__add__(self._as_pbexpr())

    def __sub__(self, other):
        return self._as_pbexpr().__sub__(other)

    def __rsub__(self, other):
        return PBExpr.from_item(other).__sub__(self._as_pbexpr())

    def __floordiv__(self, divisor: int):
        if isinstance(divisor, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, divisor, op="//")
        if isinstance(divisor, bool):
            raise ValueError("Divisor must be strictly positive.")
        if not isinstance(divisor, int):
            raise TypeError("Divisor must be an integer.")
        if divisor <= 0:
            raise ValueError("Divisor must be strictly positive.")
        return DivExpr(self, divisor)

    def scale(self, factor: int):
        """Return a lazy derived integer expression for ``self * factor``."""
        if isinstance(factor, bool):
            raise ValueError("Scale factor must be strictly positive.")
        if not isinstance(factor, int):
            raise TypeError("Scale factor must be an integer.")
        if factor == 0:
            raise ValueError("Scale factor must be nonzero.")
        return ScaleExpr(self, factor)

    def __mod__(self: _LazyIntExpr | IntVar, divisor: int) -> ModExpr:
        if isinstance(divisor, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, divisor, op="%")
        if isinstance(divisor, bool):
            raise ValueError("Divisor must be strictly positive.")
        if not isinstance(divisor, int):
            raise TypeError("Divisor must be an integer.")
        if divisor <= 0:
            raise ValueError("Divisor must be strictly positive.")
        return ModExpr(self, divisor)

    def __pow__(self, exponent):
        return self._model.power(self, exponent)

    @property
    def lb(self) -> int:  # pragma: no cover - overridden by subclasses
        """Lower bound for this lazy integer expression."""
        raise NotImplementedError

    @property
    def ub(self) -> int:  # pragma: no cover - overridden by subclasses
        """Upper bound for this lazy integer expression."""
        raise NotImplementedError


class AbsExpr(_LazyIntExpr):
    """Lazy exact absolute value of an integer expression."""

    __slots__ = ("_src", "_lb", "_ub")

    def __init__(self, source):
        from .globals.nonlinear import expression_bounds

        lo, hi = expression_bounds(source)
        model = source.literal._model if isinstance(source, Term) else source._model
        super().__init__(model)
        if isinstance(source, PBExpr):
            source = PBExpr._from_terms_trusted(
                model,
                list(source.terms),
                source.constant,
                int_terms=list(source.int_terms),
                collapsed=True,
            )
        self._src = source
        self._lb = lo if lo >= 0 else -hi if hi <= 0 else 0
        self._ub = max(abs(lo), abs(hi))

    @property
    def lb(self):
        return self._lb

    @property
    def ub(self):
        return self._ub

    def __abs__(self):
        return self

    def _realize(self):
        if self._realized is None:
            self._realized = self._model.abs(self._src)
        return self._realized


class PowerExpr(_LazyIntExpr):
    """Nonnegative constant power with direct integer-bound comparisons."""

    __slots__ = ("_src", "_exponent", "_bounds")

    def __init__(self, source, exponent):
        super().__init__(source._model)
        self._src, self._exponent = source, exponent
        self._bounds = None

    def _power_bounds(self):
        if self._bounds is None:
            x, exponent = self._src, self._exponent
            if not exponent:
                self._bounds = (1, 1)
                return self._bounds
            endpoints = x.lb**exponent, x.ub**exponent
            low = 0 if exponent and exponent % 2 == 0 and x.lb <= 0 <= x.ub else min(endpoints)
            self._bounds = low, max(endpoints)
        return self._bounds

    @property
    def lb(self):
        return self._power_bounds()[0]

    @property
    def ub(self):
        return self._power_bounds()[1]

    def _realize(self):
        if self._realized is None:
            if self.lb == self.ub:
                self._realized = self._model.as_int(self.lb)
            else:
                factor = self._src._realize() if isinstance(self._src, _LazyIntExpr) else self._src
                from .globals.power import materialize_power

                projected = materialize_power(factor, self._exponent, self.lb, self.ub)
                if projected is not None:
                    self._realized = projected
                    return projected
                result = None
                exponent = self._exponent
                while exponent:
                    if exponent & 1:
                        result = factor if result is None else self._model.product(result, factor)
                    exponent >>= 1
                    if exponent:
                        factor = self._model.product(factor, factor)
                self._realized = result
        return self._realized

    def _compare_constant(self, op, rhs):
        from .globals.power import compare_power

        source = self._src
        if self._exponent and isinstance(source, _LazyIntExpr):
            source = source._realize()
        return compare_power(source, self._exponent, op, rhs)


class NValueExpr(_LazyIntExpr):
    """Distinct-value count with lazy PB construction."""

    __slots__ = ("_items", "_excluded", "_pb", "_lb", "_ub")

    def __init__(self, model, items, excluded):
        from .globals.counting import nvalue_bounds

        super().__init__(model)
        items = tuple({id(x): x for x in items}.values())
        roots, self._ub = nvalue_bounds(items, excluded)
        self._lb = len(roots)
        self._items = sorted(items, key=lambda x: id(x) not in roots)
        self._excluded = excluded
        self._pb = None

    @property
    def lb(self):
        return self._lb

    @property
    def ub(self):
        return self._ub

    def _as_pbexpr(self):
        from .globals.counting import nvalue

        if self._pb is None:
            self._pb = (
                PBExpr(self._model, [], self.lb)
                if self.lb == self.ub
                else nvalue(self._model, self._items, set(self._excluded))
            )
        return self._pb

    def _seek_few(self):
        """Use value columns where the count is only bounded from above.

        The pairwise form is kept by default because its bound by the number
        of items helps when the count is pushed up, which is useless here.
        Columns grow with the domains, so very wide ones keep the default.
        """
        from .globals.counting import nvalue

        size = sum(x.ub - x.lb + 1 for x in self._items)
        if self._pb is None and self.lb != self.ub and size <= 4 * len(self._items) ** 2:
            self._pb = nvalue(self._model, self._items, set(self._excluded), columns=True)

    @property
    def terms(self):
        return self._as_pbexpr().terms

    @property
    def constant(self):
        return self._as_pbexpr().constant

    def __mul__(self, other):
        return self._as_pbexpr() * other

    __rmul__ = __mul__

    def _realize(self):
        if self._realized is None:
            model = self._model
            result = model.int(model._reserve_name(None), self.lb, self.ub)
            if self.lb != self.ub:
                # The exact count is an unconditional definition, but its
                # representation must still be selected by the batch compiler.
                model.__iand__(result == self._as_pbexpr())
            self._realized = result
        return self._realized

    def _compare_constant(self, op, rhs):
        from .globals.common import _excluded, _group

        model, items, excluded = self._model, self._items, self._excluded
        if self.lb == self.ub or rhs < self.lb or rhs > self.ub:
            compare = {"==": eq, "!=": ne, ">": gt, ">=": ge, "<": lt, "<=": le}[op]
            return _deferred_constant_constraint(model, compare(self.lb, rhs))
        negate = op == "!="
        if op == "<":
            op, rhs = "<=", rhs - 1
        elif op == ">":
            op, rhs = ">=", rhs + 1
        if (op == "<=" and rhs >= self.ub) or (op == ">=" and rhs <= self.lb):
            return _deferred_constant_constraint(model, True)
        if (op == "<=" and rhs < self.lb) or (op == ">=" and rhs > self.ub):
            return _deferred_constant_constraint(model, False)
        if op == ">=" and rhs == 2 and len(items) != 2:
            op, rhs, negate = "<=", 1, True

        if rhs == len(items) and op in ("==", "!=", ">="):
            relation = model.vector(items).all_different()
            if not excluded and len(items) >= 4:
                lo, hi = min(x.lb for x in items), max(x.ub for x in items)
                if hi - lo + 1 == len(items):
                    from .globals.counting import missing_value

                    relation = _ReifiableClauseGroup(
                        model, relation._realize, lambda: missing_value(model, items, lo)
                    )
                    relation._semantic_deferred = True
            if excluded:
                relation = _group(
                    model, (relation, *(~_excluded(model, item, excluded) for item in items))
                )
        elif rhs == 1 and op in ("==", "!=", "<="):
            relation = (
                model.all_equal_except(items, excluded) if excluded else model.all_equal(items)
            )
            if excluded and op != "<=":
                relation = _group(
                    model,
                    (
                        relation,
                        Clause(model, [~_excluded(model, item, excluded) for item in items]),
                    ),
                )
        else:
            if op == "<=":
                self._seek_few()
            return None
        return relation.implies(model._get_bool_constant_literal(False)) if negate else relation


class DivExpr(_LazyIntExpr):
    """Lazy ``IntVar // constant`` derived integer expression."""

    __slots__ = ("_src", "_divisor", "_lb", "_ub")

    def __init__(self, src: "IntVar | _LazyIntExpr", divisor: int):
        super().__init__(src._model)
        self._src = src
        self._divisor = divisor
        self._lb = src.lb // divisor
        self._ub = src.ub // divisor

    @property
    def lb(self) -> int:
        """Lower bound of this lazy quotient expression."""
        return self._lb

    @property
    def ub(self) -> int:
        """Upper bound of this lazy quotient expression."""
        return self._ub

    def _realize(self) -> "IntVar":
        if self._realized is None:
            self._realized = self._model.floor_div(self._src, self._divisor)
        return self._realized


class ModExpr(_LazyIntExpr):
    """Lazy integer remainder for a positive constant divisor."""

    __slots__ = ("_src", "_divisor", "_lb", "_ub")

    def __init__(self, src: "IntVar | _LazyIntExpr", divisor: int):
        super().__init__(src._model)
        self._src = src
        self._divisor = divisor
        if src.lb // divisor == src.ub // divisor:
            self._lb, self._ub = src.lb % divisor, src.ub % divisor
        else:
            self._lb, self._ub = 0, divisor - 1

    @property
    def lb(self) -> int:
        return self._lb

    @property
    def ub(self) -> int:
        return self._ub

    def _realize(self) -> "IntVar":
        if self._realized is None:
            self._realized = self._model.modulo(self._src, self._divisor)
        return self._realized


class ScaleExpr(_LazyIntExpr):
    """Lazy ``IntVar * constant`` derived integer expression."""

    __slots__ = ("_src", "_factor", "_lb", "_ub")

    def __init__(self, src: "IntVar | _LazyIntExpr", factor: int):
        super().__init__(src._model)
        self._src = src
        self._factor = factor
        self._lb = min(src.lb * factor, src.ub * factor)
        self._ub = max(src.lb * factor, src.ub * factor)

    @property
    def lb(self) -> int:
        """Lower bound of this lazy scaled expression."""
        return self._lb

    @property
    def ub(self) -> int:
        """Upper bound of this lazy scaled expression."""
        return self._ub

    def _realize(self) -> "IntVar":
        if self._realized is None:
            self._realized = self._model.scale(self._src, self._factor)
        return self._realized


class MaxExpr(_LazyIntExpr):
    """Lazy vector aggregate/bound derived integer expression."""

    __slots__ = ("_items", "_kind", "_name", "_lb", "_ub", "_ranks", "_keys")

    def __init__(
        self, model: "Model", items: Sequence["IntVar"], kind: str, name: Optional[str] = None
    ):
        super().__init__(model)
        self._items = tuple(items)
        self._kind = kind
        self._name = name
        self._ranks = {}
        self._keys = []
        assert kind in {"max", "min", "upper_bound", "lower_bound"}, (
            f"Unknown aggregate kind {kind!r}"
        )
        if kind in {"max", "upper_bound"}:
            self._lb = max(x.lb for x in self._items)
            self._ub = max(x.ub for x in self._items)
        else:
            self._lb = min(x.lb for x in self._items)
            self._ub = min(x.ub for x in self._items)

    @property
    def lb(self) -> int:
        """Lower bound of this lazy aggregate expression."""
        return self._lb

    @property
    def ub(self) -> int:
        """Upper bound of this lazy aggregate expression."""
        return self._ub

    def _make_rank(self, k):
        from .compilation.circuit import ExactCircuit

        sources = [x >= k for x in self._items if x.lb < k <= x.ub]
        with ExactCircuit(self._model, shared=True) as circuit:
            if self._kind == "max":
                signal = circuit.or_many(sources)
            else:
                signal = circuit.or_many(~lit for lit in sources)
                signal = not signal if isinstance(signal, bool) else ~signal
        return (
            self._model._get_bool_constant_literal(signal) if isinstance(signal, bool) else signal
        )

    def _rank(self, k):
        if k <= self.lb or k > self.ub:
            return self._model._get_bool_constant_literal(k <= self.lb)
        if k not in self._ranks:
            signal = self._make_rank(k)
            # Preserve propagation between neighboring requested thresholds.
            i = bisect_left(self._keys, k)
            if i:
                self._model._hard.append(
                    Clause(self._model, [~signal, self._ranks[self._keys[i - 1]]])
                )
            if i < len(self._keys):
                self._model._hard.append(Clause(self._model, [signal, ~self._ranks[self._keys[i]]]))
            self._keys.insert(i, k)
            self._ranks[k] = signal
        return self._ranks[k]

    def _complete_ladder(self, name):
        bits = []
        for k in range(self.lb + 1, self.ub + 1):
            signal = self._ranks[k] if k in self._ranks else self._make_rank(k)
            if bits and (k not in self._ranks or k - 1 not in self._ranks):
                self._model._hard.append(Clause(self._model, [~signal, bits[-1]]))
            bits.append(signal)
        self._model._reserve_container_name(name)
        result = IntVar.__new__(IntVar)
        result._initialize(self._model, name, self.lb, self.ub, bits, is_view=True)
        self._realized = result
        return result

    def _compare_constant(self, op, rhs):
        from .globals.common import _group

        if self._kind not in ("min", "max") or self._name is not None or self._realized is not None:
            return NotImplemented
        # Derived integers can allocate on access to physical slots.
        if any(x.encoding == "binary" for x in self._items):
            return NotImplemented
        if op in ("==", "!="):
            lo, hi = self._rank(rhs), self._rank(rhs + 1)
            return _group(self._model, [lo, ~hi]) if op == "==" else Clause(self._model, [~lo, hi])
        rank = self._rank(rhs + int(op in ("<=", ">")))
        return rank if op in (">=", ">") else ~rank

    def _realize(self) -> "IntVar":
        if self._realized is None:
            assert self._kind in {"max", "min", "upper_bound", "lower_bound"}, (
                f"Unknown aggregate kind {self._kind!r}"
            )
            if self._kind == "max":
                self._realized = self._model.max(self._items, name=self._name)
            elif self._kind == "min":
                self._realized = self._model.min(self._items, name=self._name)
            elif self._kind == "upper_bound":
                self._realized = self._model.upper_bound(self._items, name=self._name)
            else:
                self._realized = self._model.lower_bound(self._items, name=self._name)
        return self._realized


class PBExpr(_PBComparable):
    """A weighted sum of Boolean literals and semantic integer operands.

    Integer operands remain in int_terms until an explicit lowering step.
    terms contains only the Boolean part of the unlowered expression.
    """

    __slots__ = (
        "_model",
        "terms",
        "constant",
        "int_terms",
        "_collapsed",
        "_term_index",
        "_literal_ceiling",
    )

    def __init__(
        self,
        model: Model | None,
        terms: Sequence[Term] | None = None,
        constant: int = 0,
        int_terms: Sequence[tuple[int, IntVar | _LazyIntExpr]] | None = None,
    ):
        self._model = model
        self.terms = self._collapse_terms(list(terms or []))
        if isinstance(constant, bool) or not isinstance(constant, int):
            raise TypeError("PBExpr constant must be an integer.")
        self.constant = int(constant)
        self.int_terms = [(int(c), v) for c, v in (int_terms or []) if int(c) != 0]
        self._collapsed = True
        self._term_index: dict[tuple[int, bool], int] | None = None
        self._literal_ceiling = max((t.literal.id for t in self.terms), default=0)

    @classmethod
    def _from_terms_trusted(
        cls,
        model: Model | None,
        terms: Sequence[Term],
        constant: int = 0,
        *,
        int_terms: Sequence[tuple[int, IntVar | _LazyIntExpr]] | None = None,
        collapsed: bool = True,
        literal_ceiling: int | None = None,
    ) -> "PBExpr":
        expr = cls.__new__(cls)
        expr._model = model
        expr.terms = list(terms)
        expr.constant = int(constant)
        expr.int_terms = [(int(c), v) for c, v in (int_terms or []) if int(c) != 0]
        expr._collapsed = bool(collapsed)
        expr._term_index = None
        expr._literal_ceiling = (
            max((t.literal.id for t in expr.terms), default=0)
            if literal_ceiling is None
            else literal_ceiling
        )
        return expr

    def _ensure_term_index(self) -> dict[tuple[int, bool], int]:
        if not self._collapsed:
            self.terms = self._collapse_terms(self.terms)
            self._collapsed = True
            self._term_index = None
        index = self._term_index
        if index is None:
            index = {(t.literal.id, t.literal.polarity): i for i, t in enumerate(self.terms)}
            self._term_index = index
        return index

    def _accumulate_terms_inplace(self, incoming: Sequence[Term]) -> None:
        if not incoming:
            return
        index = self._ensure_term_index()
        for t in incoming:
            key = (t.literal.id, t.literal.polarity)
            pos = index.get(key)
            if pos is None:
                if t.coefficient == 0:
                    continue
                index[key] = len(self.terms)
                self.terms.append(t)
                self._literal_ceiling = max(self._literal_ceiling, t.literal.id)
                continue

            prev = self.terms[pos]
            prev_coeff = prev.coefficient
            coeff = t.coefficient
            if isinstance(prev_coeff, float) or isinstance(coeff, float):
                new_coeff = float(prev_coeff) + float(coeff)
            else:
                new_coeff = int(prev_coeff) + int(coeff)

            if new_coeff == 0:
                self.terms.pop(pos)
                del index[key]
                for i in range(pos, len(self.terms)):
                    lit = self.terms[i].literal
                    index[(lit.id, lit.polarity)] = i
                continue

            self.terms[pos] = Term._unsafe_new(new_coeff, prev.literal)

    @staticmethod
    def _merge_int_terms(
        left: Sequence[tuple[int, IntVar | _LazyIntExpr]],
        right: Sequence[tuple[int, IntVar | _LazyIntExpr]],
        sign: int,
    ) -> list[tuple[int, IntVar | _LazyIntExpr]]:
        # Both lists belong to expressions, whose coefficients are nonzero ints.
        return [*left, *(right if sign == 1 else ((-c, v) for c, v in right))]

    @staticmethod
    def _signed_terms(terms: Sequence[Term], sign: int) -> list[Term]:
        if sign == 1:
            return list(terms)
        return [Term._unsafe_new(sign * t.coefficient, t.literal) for t in terms]

    @classmethod
    def _merge_terms_immutable(
        cls,
        lhs: "PBExpr",
        rhs: "PBExpr",
        sign: int,
    ) -> tuple[list[Term], bool]:
        rhs_terms = cls._signed_terms(rhs.terms, sign)
        if lhs._collapsed and rhs._collapsed:
            if not lhs.terms:
                return rhs_terms, True
            if not rhs_terms:
                return list(lhs.terms), True
            if (
                len(rhs_terms) == 1 and rhs_terms[0].literal.id > lhs._literal_ceiling
            ) or cls._terms_disjoint(lhs.terms, rhs_terms):
                return [*lhs.terms, *rhs_terms], True
        return [*lhs.terms, *rhs_terms], False

    def _accumulate_int_terms_inplace(
        self,
        incoming: Sequence[tuple[int, IntVar | _LazyIntExpr]],
        sign: int,
    ) -> None:
        if sign == 1:
            self.int_terms.extend((int(c), v) for c, v in incoming if int(c) != 0)
        else:
            self.int_terms.extend((-int(c), v) for c, v in incoming if int(c) != 0)

    @staticmethod
    def _collapse_terms(terms: list[Term]) -> list[Term]:
        # Collapse repeated identical literals (same var + polarity) by summing
        # coefficients. We intentionally do not fold x and ~x together here since
        # that would introduce an offset; offset normalization is handled later in
        # encoder dispatch.
        if not terms:
            return []
        if len(terms) == 1:
            return [] if terms[0].coefficient == 0 else terms
        # Very common fast path: no duplicate literals and no zero coefficients.
        # In this case we can keep the original term objects as-is.
        seen: set[tuple[int, bool]] = set()
        no_dupes = True
        all_nonzero = True
        for t in terms:
            key = (t.literal.id, t.literal.polarity)
            if key in seen:
                no_dupes = False
                break
            seen.add(key)
            if t.coefficient == 0:
                all_nonzero = False
                break
        if no_dupes and all_nonzero:
            return terms
        all_int_coeffs = True
        for t in terms:
            if isinstance(t.coefficient, float):
                all_int_coeffs = False
                break
        lit_ref: dict[tuple[int, bool], Literal] = {}
        order: list[tuple[int, bool]] = []
        if all_int_coeffs:
            acc_i: dict[tuple[int, bool], int] = {}
            for t in terms:
                key = (t.literal.id, t.literal.polarity)
                prev = acc_i.get(key)
                if prev is None:
                    acc_i[key] = int(t.coefficient)
                    lit_ref[key] = t.literal
                    order.append(key)
                else:
                    acc_i[key] = prev + int(t.coefficient)
            out_i: list[Term] = []
            for key in order:
                integer_coeff = acc_i[key]
                if integer_coeff != 0:
                    out_i.append(Term._unsafe_new(integer_coeff, lit_ref[key]))
            return out_i
        acc: dict[tuple[int, bool], int | float] = {}
        for t in terms:
            key = (t.literal.id, t.literal.polarity)
            if key not in acc:
                acc[key] = 0
                lit_ref[key] = t.literal
                order.append(key)
            previous = acc[key]
            coeff = t.coefficient
            if isinstance(previous, float) or isinstance(coeff, float):
                acc[key] = float(previous) + float(coeff)
            else:
                acc[key] = int(previous) + int(coeff)
        out: list[Term] = []
        for key in order:
            coeff = acc[key]
            if coeff != 0:
                out.append(Term._unsafe_new(coeff, lit_ref[key]))
        return out

    @classmethod
    def from_item(cls, item) -> "PBExpr":
        """Convert a supported item into a ``PBExpr``.

        Supported inputs: ``PBExpr``, ``Term``, ``Literal``, integer variables,
        lazy integer expressions, and integer constants. Integer operands
        are preserved until compilation, independently of objective settings.
        """
        if isinstance(item, NValueExpr):
            return item._as_pbexpr()
        if isinstance(item, PBExpr):
            return item
        if isinstance(item, Term):
            return cls._from_terms_trusted(item.literal._model, [item], 0, collapsed=True)
        if isinstance(item, Literal):
            return cls._from_terms_trusted(item._model, [Term(1, item)], 0, collapsed=True)
        # Keep arithmetic operands independent of objective configuration.
        # Hard compilation lowers these exactly; objective compilation first
        # quantizes the original coefficients, not representation bits.
        if type(item) is IntVar and item._offset_source is not None:
            return cls.from_item(item._offset_source) + item._offset_delta
        if isinstance(item, (IntVar, _LazyIntExpr)):
            return cls._from_terms_trusted(
                item._model, [], 0, int_terms=[(1, item)], collapsed=True
            )
        if isinstance(item, int) and not isinstance(item, bool):
            # PB constraints use integer constants. Do not accept floats here:
            # converting them with int() would silently change the constraint.
            return cls._from_terms_trusted(None, [], item, collapsed=True)
        raise TypeError(f"Unsupported PB item: {type(item)!r}")

    @staticmethod
    def _terms_disjoint(a_terms: Sequence[Term], b_terms: Sequence[Term]) -> bool:
        if not a_terms or not b_terms:
            return True
        if len(a_terms) > len(b_terms):
            a_terms, b_terms = b_terms, a_terms
        keys = {(t.literal.id, t.literal.polarity) for t in a_terms}
        for t in b_terms:
            if (t.literal.id, t.literal.polarity) in keys:
                return False
        return True

    def _merge(self, other: "PBExpr", sign: int = 1) -> "PBExpr":
        model = _ensure_same_model(self, other)
        int_terms = self._merge_int_terms(self.int_terms, other.int_terms, sign)
        terms, collapsed = self._merge_terms_immutable(self, other, sign)
        if collapsed:
            result = PBExpr._from_terms_trusted(
                model,
                terms,
                self.constant + sign * other.constant,
                collapsed=True,
                literal_ceiling=max(self._literal_ceiling, other._literal_ceiling),
            )
            result.int_terms = int_terms
            return result
        return PBExpr(model, terms, self.constant + sign * other.constant, int_terms=int_terms)

    def _realize_int_terms(self, model: "Model") -> "PBExpr":
        if not self.int_terms:
            return self
        _ensure_model(model, self)
        model._require_compilation("integer PB term lowering")
        base = PBExpr._from_terms_trusted(
            model, self.terms, self.constant, collapsed=self._collapsed
        )

        def lower_term(coeff, item):
            source = (item._realize() if isinstance(item, _LazyIntExpr) else item)._as_pbexpr()
            return source if type(coeff) is int and coeff == 1 else coeff * source

        return sum_expr((lower_term(coeff, item) for coeff, item in self.int_terms), start=base)

    def __add__(self, other):
        return self._merge(PBExpr.from_item(other), +1)

    def __radd__(self, other):
        return PBExpr.from_item(other)._merge(self, +1)

    def __sub__(self, other):
        return self._merge(PBExpr.from_item(other), -1)

    def __rsub__(self, other):
        return PBExpr.from_item(other)._merge(self, -1)

    def __iadd__(self, other):
        # Immutable-by-operator contract: `x += y` returns a new PBExpr.
        return self._merge(PBExpr.from_item(other), +1)

    def __isub__(self, other):
        # Immutable-by-operator contract: `x -= y` returns a new PBExpr.
        return self._merge(PBExpr.from_item(other), -1)

    def __mul__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, other)
        if isinstance(other, bool):
            raise TypeError(
                "PBExpr scalar multiplication requires an integer (bool is not allowed)"
            )
        if not isinstance(other, int):
            raise TypeError("PBExpr scalar multiplication requires an integer")
        return PBExpr(
            self._model,
            [Term(other * t.coefficient, t.literal) for t in self.terms],
            other * self.constant,
            int_terms=[(other * c, v) for c, v in self.int_terms],
        )

    def __rmul__(self, other):
        return self.__mul__(other)

    def __floordiv__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, other, op="//")
        raise TypeError(
            "Floor division is only supported on IntVar/Int-like expressions with an integer constant divisor."
        )

    def __rfloordiv__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(other, self, op="//")
        raise TypeError(
            "Floor division is only supported on IntVar/Int-like expressions with an integer constant divisor."
        )

    def __neg__(self):
        return PBExpr(
            self._model,
            [Term(-t.coefficient, t.literal) for t in self.terms],
            -self.constant,
            int_terms=[(-c, v) for c, v in self.int_terms],
        )

    def __pos__(self):
        return self

    def add(self, other, *, inplace: bool = False) -> "PBExpr":
        """Add a PB-compatible item to this expression when ``inplace=True``.

        Warning:
            Mutation requires ``inplace=True``. Prefer ``expr + x`` (or
            ``expr += x`` with rebinding) for immutable operator behavior.
        """
        if not inplace:
            raise TypeError("PBExpr.add() requires keyword argument inplace=True to mutate.")
        other_expr = PBExpr.from_item(other)
        model = _ensure_same_model(self, other_expr)
        if self._model is None:
            self._model = model
        if other_expr.terms:
            self._accumulate_terms_inplace(other_expr.terms)
        self.constant = self.constant + other_expr.constant
        if other_expr.int_terms:
            self._accumulate_int_terms_inplace(other_expr.int_terms, +1)
        return self

    def sub(self, other, *, inplace: bool = False) -> "PBExpr":
        """Subtract a PB-compatible item from this expression when ``inplace=True``.

        Warning:
            Mutation requires ``inplace=True``. Prefer ``expr - x`` (or
            ``expr -= x`` with rebinding) for immutable operator behavior.
        """
        if not inplace:
            raise TypeError("PBExpr.sub() requires keyword argument inplace=True to mutate.")
        other_expr = PBExpr.from_item(other)
        model = _ensure_same_model(self, other_expr)
        if self._model is None:
            self._model = model
        if other_expr.terms:
            neg_terms = [Term(-t.coefficient, t.literal) for t in other_expr.terms]
            self._accumulate_terms_inplace(neg_terms)
        self.constant = self.constant - other_expr.constant
        if other_expr.int_terms:
            self._accumulate_int_terms_inplace(other_expr.int_terms, -1)
        return self

    def __repr__(self) -> str:
        return f"PBExpr(terms={self.terms!r}, int_terms={self.int_terms!r}, c={self.constant})"


def _coerce_pb_comparison_operand(value) -> PBExpr | None:
    """Return a non-materializing PB view of a supported comparison operand."""
    if isinstance(value, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
        return PBExpr.from_item(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return PBExpr.from_item(value)
    return None


# ``a op b`` is ``b reversed(op) a``, and ``-a reversed(op) -b``.
_REVERSED_COMPARISONS = {"==": "==", "!=": "!=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
_NEGATED_COMPARISONS = {"==": "!=", "!=": "==", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}


def _compare_pb_operands(lhs, op: str, rhs):
    """Build a PB comparison when both operands have a PB representation."""
    if isinstance(lhs, MaxExpr) and type(rhs) is int:
        specialized = lhs._compare_constant(op, rhs)
        if specialized is not NotImplemented:
            return specialized
    if isinstance(lhs, PowerExpr) and type(rhs) is int:
        return lhs._compare_constant(op, rhs)
    if isinstance(lhs, NValueExpr) and type(rhs) is int:
        specialized = lhs._compare_constant(op, rhs)
        if specialized is not None:
            return specialized
    lhs_expr = _coerce_pb_comparison_operand(lhs)
    rhs_expr = _coerce_pb_comparison_operand(rhs)
    if rhs_expr is None:
        from .globals.partial_integer import PartialInt
        from .variables import _IndexedInt, _INTEGER_COMPARISONS

        if isinstance(rhs, PartialInt) or (
            isinstance(lhs, IntVar) and isinstance(rhs, _IndexedInt)
        ):
            return _INTEGER_COMPARISONS[_REVERSED_COMPARISONS[op]](rhs, lhs)
    if lhs_expr is None or rhs_expr is None:
        return NotImplemented
    model = _ensure_same_model(lhs_expr, rhs_expr)
    if model is None:
        return NotImplemented
    return PBConstraint(model, lhs_expr, op, rhs_expr)


class PBConstraint:
    """Immutable lazy PB comparator descriptor compiled on demand.

    Instances are produced by comparing :class:`PBExpr` objects (or compatible
    operands) and preserve comparator metadata until compilation.
    """

    __slots__ = ("_model", "_lhs", "_op", "_rhs", "_conditions", "_compiled")

    __bool__ = _no_truth_value

    def __init__(
        self,
        model: "Model",
        lhs: PBExpr,
        op: str,
        rhs: PBExpr,
        conditions: Sequence[Literal] | None = None,
    ):
        self._model = model
        self._lhs = PBExpr._from_terms_trusted(
            model,
            lhs.terms,
            lhs.constant,
            int_terms=lhs.int_terms,
            collapsed=lhs._collapsed,
            literal_ceiling=lhs._literal_ceiling,
        )
        self._op = op
        self._rhs = PBExpr._from_terms_trusted(
            model,
            rhs.terms,
            rhs.constant,
            int_terms=rhs.int_terms,
            collapsed=rhs._collapsed,
            literal_ceiling=rhs._literal_ceiling,
        )
        self._conditions = tuple(conditions or ())
        self._compiled: ClauseGroup | None = None

    def _derive(self, op: str, conditions=()) -> "PBConstraint":
        """Share private operand snapshots; each relation owns its compilation cache.

        Public construction snapshots mutable PBExpr inputs. These private
        operands are read-only to compiler consumers; deriving a guard or
        opposite comparison does not snapshot them again.
        """
        result = PBConstraint.__new__(PBConstraint)
        result._model = self._model
        result._lhs, result._rhs = self._lhs, self._rhs
        result._op = op
        result._conditions = tuple(conditions)
        result._compiled = None
        return result

    def only_if(self, condition: Literal) -> "PBConstraint":
        """Return a new PB constraint gated by a literal.

        Meaning: ``condition -> PB``.
        """
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        return self._derive(self._op, (*self._conditions, condition))

    def __or__(self, other):
        if not isinstance(other, Literal):
            raise TypeError("PB constraint OR only supports Literal operands.")
        return self.only_if(~other)

    def __ror__(self, other):
        return self.__or__(other)

    def _negated(self) -> "PBConstraint | tuple[PBConstraint, PBConstraint]":
        # Logical negation of the PB comparator. Equality negation is a disjunction.
        if self._op == "<=":
            return self._derive(">")
        if self._op == "<":
            return self._derive(">=")
        if self._op == ">=":
            return self._derive("<")
        if self._op == ">":
            return self._derive("<=")
        if self._op == "==":
            return (
                self._derive("<"),
                self._derive(">"),
            )
        if self._op == "!=":
            return self._derive("==")
        raise ValueError(f"Unsupported comparator {self._op!r}")

    def implies(self, target):
        """Return encoding of ``PB -> literal`` for the supported safe subset.

        The target must be a :class:`Literal`. The implementation uses safe
        contrapositive rewrites (and a selector split for equality antecedents).
        """
        # Safe subset: PB antecedent may imply a Literal via contrapositive.
        if not isinstance(target, Literal):
            raise _detection_error()
        if self._conditions:
            # This object already represents a gated implication-like form.
            # Using it as an antecedent creates a complex source.
            raise _detection_error()
        _ensure_same_model_pair_fast(self, target)
        neg = self._negated()
        if isinstance(neg, PBConstraint):
            return neg.only_if(~target)

        # Equality antecedent: (~target) -> (A OR B), where A/B are PB constraints.
        # Encode the disjunction with a selector and two half-reified branches.
        left, right = neg
        result = _ReifiableClauseGroup(
            self._model,
            lambda: (
                left.only_if(~target).only_if((sel := self._model.bool()))._compile_clauses()
                & right.only_if(~target).only_if(~sel)._compile_clauses()
            ),
            lambda: self._compile_clauses() & ~target,
        )
        result._semantic_deferred = _requires_deferred_dependencies(self, target)
        return result

    def iff(self, indicator: Literal) -> _ReifiableClauseGroup:
        """Return a lazy encoding of ``indicator <-> self``.

        For a gated PB constraint, the represented formula is the implication
        from all its conditions to the comparison.
        """
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)
        # Native affine reification has two exact conditional descriptors.
        # Keep them together until the hard posting boundary. The ordinary
        # clause-group builder remains available for soft/composed consumers.
        semantic = self._model._semantic
        if (
            not semantic.active
            and not self._conditions
            and self._compiled is None
            and (self._lhs.int_terms or self._rhs.int_terms)
        ):
            from .compilation.presolve.native_metadata import SemanticReification, plain_affine

            if plain_affine(self, IntVar):
                return SemanticReification(self, indicator)
        positive = self.only_if(indicator)
        comparison = self._derive(self._op)
        negative = comparison.implies(indicator)

        def build() -> ClauseGroup:
            shared = self._model._try_reify_cardinality(self, indicator)
            if shared is not None:
                return shared
            result = positive._compile_clauses()
            for condition in self._conditions:
                result = result & condition.only_if(~indicator)
            reverse = (
                negative._compile_clauses() if isinstance(negative, PBConstraint) else negative
            )
            return result & reverse

        group_type = _ReifiableClauseGroup
        if not semantic.active and (self._lhs.int_terms or self._rhs.int_terms):
            from .compilation.presolve.native_metadata import SemanticGlobal

            group_type = SemanticGlobal
        result = group_type(self._model, build, lambda: self.iff(~indicator)._realize())
        result._semantic_deferred |= _requires_deferred_dependencies(positive)
        return result

    @clause_inspection
    def clauses(self) -> ClauseGroup:
        """Explicitly inspect an independently mutable compiled clause group."""
        return self._compile_clauses()

    def _compile_clauses(self) -> ClauseGroup:
        """Internal lowering must already have permission to materialize."""
        if self._compiled is None:
            self._compiled = self._model._compile_pb_compare(
                self._lhs,
                self._op,
                self._rhs,
                conditions=self._conditions,
            )
        return self._compiled._copy()

    def __repr__(self) -> str:
        return f"PBConstraint(op={self._op!r}, gated={len(self._conditions)})"


from .variables import IntVar

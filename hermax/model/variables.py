from __future__ import annotations
import math
import operator as _operator
import sys
import time
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from functools import reduce
from heapq import merge
from itertools import groupby
from numbers import Integral
from typing import (
    Callable,
    Iterable,
    Mapping,
    Optional,
    Sequence,
    TYPE_CHECKING,
    Any,
    ClassVar,
    cast,
)
from hermax.formula import CNF, WCNF
from hermax.internal._clause_storage import ClauseStorage
from .integer.views import binary_view as _binary_view_for
from hermax.internal.operation_cache import _Identity, cached_operation
from hermax.encoder._packed import encode_amo as _encode_amo
from hermax.utils import batcher_odd_even_unary_add_network
from pysat.solvers import Solver as PySATSolver
from hermax.non_incremental import RC2 as HermaxRC2


if TYPE_CHECKING:
    from .core import Model

from .expressions import (
    _NEGATED_COMPARISONS,
    AbsExpr,
    Clause,
    ClauseGroup,
    DeferredClauseGroup,
    DivExpr,
    IntRelation,
    Literal,
    MaxExpr,
    ModExpr,
    NValueExpr,
    PBConstraint,
    PBExpr,
    PowerExpr,
    ScaleExpr,
    Term,
    sum_expr,
    _detection_error,
    _nonlinear_error,
    _ensure_same_model,
    _ensure_same_model_pair_fast,
    _compare_pb_operands,
    _unsupported_comparison_error,
    _LazyIntExpr,
    _no_truth_value,
    _ReifiableClauseGroup,
    _BooleanComposition,
    _PredicateLiteral,
    _deferred_constant_constraint,
)
from .compilation.circuit import ExactCircuit
from .integer.thresholds import ThresholdLiterals
from .integer import binary as _binary_integer
from .globals.all_different import (
    filter_domains as _filter_all_different_domains,
    integer_pairwise_rows as _integer_pairwise_rows,
    prefer_bipartite as _prefer_bipartite_all_different,
    prefer_binary_bipartite as _prefer_binary_bipartite_all_different,
)
from .compilation.presolve.native_metadata import SemanticGlobal, GlobalFacts, SemanticComparison
from .compilation.presolve.kernels import order_window, ladder_implications


_INTEGER_COMPARISONS = {
    "<=": _operator.le,
    "<": _operator.lt,
    ">=": _operator.ge,
    ">": _operator.gt,
    "==": _operator.eq,
    "!=": _operator.ne,
}


def _integer_runs(values: Iterable[int]) -> list[tuple[int, int]]:
    """Coalesce strictly increasing values into closed intervals."""
    runs: list[tuple[int, int]] = []
    for value in values:
        if runs and value == runs[-1][1] + 1:
            runs[-1] = runs[-1][0], value
        else:
            runs.append((value, value))
    return runs


def _no_identity_comparison(self, other):
    """Python would otherwise compare object identity and return a plain bool."""
    raise TypeError(f"{type(self).__name__} does not support == or !=; compare its items instead.")


class IntSetVar:
    """Finite set variable over integers, encoded as one membership literal per value."""

    __slots__ = ("_model", "name", "universe", "_member_lits", "_contains_cache")

    __bool__ = _no_truth_value

    def __init__(self, model: "Model", name: str, universe: Sequence[int]):
        self._initialize(model, name, self._normalize_universe(universe))

    @staticmethod
    def _normalize_universe(values):
        unique = set()
        for v in values:
            if isinstance(v, bool) or not isinstance(v, int):
                raise TypeError("IntSetVar universe values must be integers.")
            unique.add(int(v))
        return tuple(sorted(unique))

    @classmethod
    def _from_universe(cls, model, name, universe):
        """Share a validated sorted tuple, with independent membership literals."""
        model._reserve_container_name(name)
        result = cls.__new__(cls)
        result._initialize(model, name, universe)
        return result

    def _initialize(self, model, name, universe):
        self._model = model
        self.name = name
        self.universe = universe
        self._member_lits: dict[int, Literal] = {
            v: model.bool(f"{name}::in[{v}]") for v in self.universe
        }
        self._contains_cache: dict[_Identity, Literal] = {}

    def _lit_for_value(self, value: int) -> Literal:
        lit = self._member_lits.get(int(value))
        if lit is not None:
            return lit
        return self._model._get_bool_constant_literal(False)

    def _combined_universe(self, other):
        return (value for value, _ in groupby(merge(self.universe, other.universe)))

    @staticmethod
    def _coerce_constant_values(values) -> set[int]:
        if not isinstance(values, (set, frozenset, list, tuple)):
            raise TypeError("Set constants must be a set/list/tuple of integers.")
        out: set[int] = set()
        for v in values:
            if isinstance(v, bool) or not isinstance(v, int):
                raise TypeError("Set constants must contain integers only.")
            out.add(int(v))
        return out

    def contains(self, value: int | "IntVar") -> Literal:
        """Return an indicator for membership in the selected set value.

        For an ``IntVar`` argument, the indicator is true exactly when the
        chosen integer is selected by this set variable, not merely when it
        belongs to the set's declared universe.
        """
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            key = _Identity(value)
            cached = self._contains_cache.get(key)
            if cached is not None:
                return cached

            if value.lb == value.ub:
                return self._lit_for_value(value.lb)
            universe = self.universe
            first = bisect_left(universe, value.lb)
            if first == len(universe) or universe[first] > value.ub:
                lit = self._model._get_bool_constant_literal(False)
                self._contains_cache[key] = lit
                return lit

            b = self._model._predicate_bool(lambda result: result[value] in result[self])

            def definition():
                physical = value._lowering_integer() if type(value) is IntVar else value
                lo = bisect_left(universe, physical.lb, first)
                candidates = universe[lo : bisect_right(universe, physical.ub, lo)]
                if not candidates:
                    return ClauseGroup(self._model, [Clause(self._model, [~b])])
                if physical.lb == physical.ub:
                    return self._model._equiv_literals_group(b, self._member_lits[physical.lb])
                owner = physical._encoding_owner()
                reuse = any(
                    candidate - physical.lb + owner.lb in owner._eq_lits for candidate in candidates
                )
                # Public equality predicates can predate the selected encoding.
                logical = value
                while type(logical) is IntVar and logical._offset_source is not None:
                    logical = logical._offset_source
                public = logical._lazy_predicates if type(logical) is IntVar else None
                if public is not None:
                    reuse = reuse or any(
                        ("eq", candidate - value.lb + logical.lb) in public
                        for candidate in candidates
                    )
                if reuse:
                    equalities = [value == candidate for candidate in candidates]
                    guards = ([~equal] for equal in equalities)
                    clauses = [Clause(self._model, [~b, *equalities])]
                else:
                    guards = (
                        [~atom for atom in physical._exact_value_atoms(candidate)]
                        for candidate in candidates
                    )
                    allowed = physical._allowed_runs(_integer_runs(candidates))
                    clauses = list(allowed.only_if(b)._enforcement_rows())
                for candidate, guard in zip(candidates, guards):
                    member = self._member_lits[candidate]
                    clauses.append(Clause(self._model, [*guard, ~b, member]))
                    clauses.append(Clause(self._model, [*guard, ~member, b]))
                return ClauseGroup(self._model, clauses)

            self._model._register_literal_definition(
                b, DeferredClauseGroup(self._model, definition, semantic_deferred=True)
            )
            self._contains_cache[key] = b
            return b

        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("contains() expects an integer or IntVar.")
        return self._lit_for_value(int(value))

    def cardinality(self) -> PBExpr:
        """Return cardinality expression ``|self|``."""
        return PBExpr(self._model, [Term(1, lit) for lit in self._member_lits.values()], 0)

    @cached_operation()
    def card(self, name: Optional[str] = None) -> "IntVar":
        """Return an integer variable equal to this set's cardinality.

        Its clauses are added lazily, when the result is used in a constraint,
        export, or solve.
        """
        out_name = self._model._reserve_name(None) if name is None else name
        n = len(self.universe)
        out = self._model.int(out_name, lb=0, ub=n)
        if n == 0:
            return out

        self._model.__iand__(PBExpr.from_item(out) == self.cardinality())

        return out

    def subset_of(self, other: "IntSetVar") -> ClauseGroup:
        if not isinstance(other, IntSetVar):
            raise TypeError("subset_of() expects IntSetVar.")
        _ensure_same_model_pair_fast(self, other)
        if self is other:
            return ClauseGroup(self._model, [])
        clauses = []
        for value, left in self._member_lits.items():
            right = other._member_lits.get(value)
            literals = [~left] if right is None else [~left, right]
            clauses.append(Clause(self._model, literals))
        return ClauseGroup(self._model, clauses)

    def superset_of(self, other: "IntSetVar") -> ClauseGroup:
        if not isinstance(other, IntSetVar):
            raise TypeError("superset_of() expects IntSetVar.")
        _ensure_same_model_pair_fast(self, other)
        return other.subset_of(self)

    def _eq_group_set(self, other: "IntSetVar") -> ClauseGroup:
        return self.subset_of(other) & other.subset_of(self)

    def _eq_group_constant(self, values) -> ClauseGroup:
        const_vals = self._coerce_constant_values(values)
        if any(v not in self._member_lits for v in const_vals):
            return ClauseGroup(self._model, [Clause(self._model, [])])
        clauses: list[Clause] = []
        for v in self.universe:
            lit = self._member_lits[v]
            clauses.append(Clause(self._model, [lit if v in const_vals else ~lit]))
        return ClauseGroup(self._model, clauses)

    def _neq_group_set(self, other: "IntSetVar") -> ClauseGroup:
        _ensure_same_model_pair_fast(self, other)
        if self is other:
            return _deferred_constant_constraint(self._model, False)

        def _build() -> ClauseGroup:
            circuit = ExactCircuit(self._model, packed=True)
            left, right = self._member_lits, other._member_lits
            differences = (
                circuit.xor2(left.get(v, False), right.get(v, False))
                for v in self._combined_universe(other)
            )
            circuit.clauses.append(
                tuple(self._model._lit_to_dimacs(d) for d in differences if d is not False)
            )
            return ClauseGroup._from_dimacs_trusted(self._model, circuit.clauses)

        return _ReifiableClauseGroup(self._model, _build, lambda: self._eq_group_set(other))

    def _neq_group_constant(self, values) -> ClauseGroup:
        const_vals = self._coerce_constant_values(values)
        outside = [v for v in const_vals if v not in self._member_lits]
        if outside:
            return ClauseGroup(self._model, [])

        def _build() -> ClauseGroup:
            differences = [
                ~lit if value in const_vals else lit for value, lit in self._member_lits.items()
            ]
            return ClauseGroup(self._model, [Clause(self._model, differences)])

        return _ReifiableClauseGroup(
            self._model, _build, lambda: self._eq_group_constant(const_vals)
        )

    @cached_operation()
    def _binary_set_op(
        self, other: "IntSetVar", op: str, name: Optional[str] = None
    ) -> "IntSetVar":
        if not isinstance(other, IntSetVar):
            raise TypeError("set operation expects IntSetVar.")
        _ensure_same_model_pair_fast(self, other)
        if op not in ("union", "intersection", "difference", "symdiff"):
            raise ValueError(f"Unknown set op {op!r}")
        vals = tuple(self._combined_universe(other))
        out_name = self._model._reserve_name(None) if name is None else name
        out = IntSetVar._from_universe(self._model, out_name, vals)
        for v in vals:
            a = self._member_lits.get(v)
            b = other._member_lits.get(v)
            r = out._member_lits[v]
            if a is None or b is None:
                if op == "intersection" or (op == "difference" and a is None):
                    group = ClauseGroup(self._model, [Clause(self._model, [~r])])
                else:
                    source = b if a is None else a
                    assert source is not None
                    group = self._model._equiv_literals_group(r, source)
            elif op == "symdiff":
                rows = ([a, b, ~r], [~a, ~b, ~r], [~a, b, r], [a, ~b, r])
                group = ClauseGroup(self._model, [Clause(self._model, row) for row in rows])
            else:
                # The others are one OR gate, up to the signs of its literals.
                out_lit, x, y = {
                    "union": (r, a, b),
                    "intersection": (~r, ~a, ~b),
                    "difference": (~r, ~a, b),
                }[op]
                rows = ([~out_lit, x, y], [~x, out_lit], [~y, out_lit])
                group = ClauseGroup(self._model, [Clause(self._model, row) for row in rows])
            self._model._register_literal_definition(r, group)
        return out

    def union(self, other: "IntSetVar", *, name: Optional[str] = None) -> "IntSetVar":
        return self._binary_set_op(other, "union", name=name)

    def intersection(self, other: "IntSetVar", *, name: Optional[str] = None) -> "IntSetVar":
        return self._binary_set_op(other, "intersection", name=name)

    def difference(self, other: "IntSetVar", *, name: Optional[str] = None) -> "IntSetVar":
        return self._binary_set_op(other, "difference", name=name)

    def symmetric_difference(
        self, other: "IntSetVar", *, name: Optional[str] = None
    ) -> "IntSetVar":
        return self._binary_set_op(other, "symdiff", name=name)

    def __or__(self, other):
        return self.union(other)

    def __and__(self, other):
        return self.intersection(other)

    def __sub__(self, other):
        return self.difference(other)

    def __xor__(self, other):
        return self.symmetric_difference(other)

    def __eq__(self, other):  # type: ignore[override]
        if isinstance(other, IntSetVar):
            return self._eq_group_set(other)
        if isinstance(other, (set, frozenset, list, tuple)):
            return self._eq_group_constant(other)
        raise _unsupported_comparison_error(self, other)

    def __ne__(self, other):  # type: ignore[override]
        if isinstance(other, IntSetVar):
            return self._neq_group_set(other)
        if isinstance(other, (set, frozenset, list, tuple)):
            return self._neq_group_constant(other)
        raise _unsupported_comparison_error(self, other)


class _FrozenList(list):
    """List-compatible immutable sequence used for public enum choices."""

    @staticmethod
    def _immutable(*_args, **_kwargs):
        raise TypeError("Enum choices are immutable.")

    __setitem__ = _immutable
    __delitem__ = _immutable
    __iadd__ = _immutable
    __imul__ = _immutable
    append = _immutable
    clear = _immutable
    extend = _immutable
    insert = _immutable
    pop = _immutable
    remove = _immutable
    reverse = _immutable
    sort = _immutable


def _is_enum_label(value):
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _validate_enum_choices(choices, nullable):
    if isinstance(choices, (str, bytes)) or not isinstance(choices, Sequence):
        raise TypeError("Enum choices must be a sequence of strings or integers.")
    if not isinstance(nullable, bool):
        raise TypeError("nullable must be a bool.")
    if not (
        all(isinstance(c, str) for c in choices)
        or all(isinstance(c, int) and not isinstance(c, bool) for c in choices)
    ):
        raise TypeError("Enum choices must be all strings or all integers.")
    if len(set(choices)) != len(choices):
        raise ValueError("Enum choices must be unique.")
    if not choices and not nullable:
        raise ValueError("Non-nullable EnumVar requires at least one choice.")


class EnumVar:
    """Finite-domain categorical variable encoded as choice literals."""

    __slots__ = ("_model", "name", "choices", "nullable", "_choice_lits")

    __bool__ = _no_truth_value

    def __init__(self, model: "Model", name: str, choices: Sequence[str | int], nullable: bool):
        self._model = model
        self.name = name
        _validate_enum_choices(choices, nullable)
        self.choices = _FrozenList(choices)
        self.nullable = nullable
        if not self.choices and not self.nullable:
            raise ValueError("Non-nullable EnumVar requires at least one choice.")
        self._choice_lits = {c: model.bool(f"{name}::{c}") for c in self.choices}
        self._add_domain_constraints()

    def _none_indicator(self) -> Literal:
        if not self.nullable:
            raise ValueError("Enum is not nullable.")

        def definition(indicator):
            choices = list(self._choice_lits.values())
            clauses = [Clause(self._model, [~indicator, ~choice]) for choice in choices]
            clauses.append(Clause(self._model, [*choices, indicator]))
            return ClauseGroup(self._model, clauses)

        return self._model.canonical_internal_bool(
            ("table_enum_none", _Identity(self)), definition=definition
        )

    def _add_domain_constraints(self) -> None:
        lits = [self._choice_lits[c] for c in self.choices]
        if not lits:
            return
        dimacs = [self._model._lit_to_dimacs(lit) for lit in lits]
        cnf = _encode_amo(dimacs, self._model._top_id(), equality=not self.nullable)
        group = self._model._cnfplus_to_clausegroup(cnf)
        if self.nullable:
            group._amo_groups = [tuple(dimacs)]
        else:
            group._eo_groups = [tuple(dimacs)]
        self._model._register_clausegroup_structure(group)
        for lit in lits:
            self._model._register_literal_definition(lit, group)

    def _choice_literal(self, value):
        if value is None:
            raise ValueError("Unknown enum choice None")
        if not _is_enum_label(value):
            raise TypeError("Enum labels must be strings or integers, not bools.")
        if self.choices and isinstance(value, str) != isinstance(self.choices[0], str):
            raise TypeError("Enum labels must match the type of the declared choices.")
        try:
            return self._choice_lits[value]
        except KeyError:
            raise ValueError(f"Unknown enum choice {value!r}") from None

    def is_in(self, choices: Sequence[str | int]) -> Clause:
        """Return a clause asserting that the enum is one of ``choices``.

        The clause reuses the enum's choice literals and adds no variables.

        Args:
            choices: Sequence of allowed enum labels.

        Returns:
            A :class:`Clause` equivalent to ``(self == c1) | (self == c2) | ...``.

        Raises:
            ValueError: If ``choices`` is empty or contains an unknown label.
        """
        seen = set()
        lits: list[Literal] = []
        for c in choices:
            self._choice_literal(c)
            if c in seen:
                continue
            seen.add(c)
            lits.append(self._choice_lits[c])
        if not lits:
            raise ValueError("EnumVar.is_in() requires at least one valid choice.")
        return Clause.from_iterable(lits)

    def is_in_or_none(self, choices: Sequence[str | int]) -> ClauseGroup:
        """Return a nullable constraint allowing ``choices`` or ``None``.

        It is valid only for nullable enums. It may return more than one clause
        and adds no auxiliary variables.

        Args:
            choices: Allowed concrete enum labels. The nullable ``None`` branch
                is always allowed by this method.

        Returns:
            A :class:`ClauseGroup` encoding membership in ``choices`` or
            ``None``.

        Raises:
            ValueError: If the enum is non-nullable, if ``choices`` contains an
                unknown label, or if ``choices`` is empty.
        """
        if not self.nullable:
            raise ValueError("EnumVar.is_in_or_none() requires a nullable enum.")
        seen = set()
        allowed_labels: list[str | int] = []
        for c in choices:
            self._choice_literal(c)
            if c in seen:
                continue
            seen.add(c)
            allowed_labels.append(c)
        if not allowed_labels:
            raise ValueError("EnumVar.is_in_or_none() requires at least one valid choice.")
        excluded = [self._choice_lits[c] for c in self.choices if c not in seen]
        clauses = [Clause(self._model, [~lit]) for lit in excluded]
        return ClauseGroup(self._model, clauses)

    def __eq__(self, other):  # type: ignore[override]
        if _is_enum_label(other):
            return self._choice_literal(other)
        if isinstance(other, EnumVar):
            _ensure_same_model_pair_fast(self, other)
            if self.choices != other.choices:
                raise ValueError("Enum equality requires matching choices.")
            if self is other:
                return ClauseGroup(self._model, [])
            clauses: list[Clause] = []
            for choice in self.choices:
                eq = self._choice_lits[choice] == other._choice_lits[choice]
                if eq is True:
                    continue
                if eq is False:
                    clauses.append(Clause(self._model, []))
                    continue
                if isinstance(eq, ClauseGroup):
                    clauses.extend(eq._enforcement_rows())
                else:
                    raise TypeError("Enum equality expected literal equivalence ClauseGroup.")
            return _EnumRelation(self._model, clauses, lambda: self != other)
        raise _unsupported_comparison_error(self, other)

    def __ne__(self, other):  # type: ignore[override]
        if _is_enum_label(other):
            return ~self._choice_literal(other)
        if isinstance(other, EnumVar):
            _ensure_same_model_pair_fast(self, other)
            if self.choices != other.choices:
                raise ValueError("Enum inequality requires matching choices.")
            if self is other:
                return ClauseGroup(self._model, [Clause(self._model, [])])
            clauses: list[Clause] = []
            # Enforce different chosen value by forbidding pairwise equal choices.
            for choice in self.choices:
                clauses.append(
                    Clause(self._model, [~self._choice_lits[choice], ~other._choice_lits[choice]])
                )
            # If both are nullable, also forbid the "both none" case.
            if self.nullable and other.nullable:
                lits = [self._choice_lits[c] for c in self.choices] + [
                    other._choice_lits[c] for c in self.choices
                ]
                clauses.append(Clause(self._model, lits))
            return _EnumRelation(self._model, clauses, lambda: self == other)
        raise _unsupported_comparison_error(self, other)


class _EnumRelation(ClauseGroup):
    """Enum comparison retaining its opposite for explicit iff()."""

    __slots__ = ("_opposite",)

    def __init__(
        self, model: "Model", clauses: Sequence[Clause], opposite: Callable[[], ClauseGroup]
    ):
        super().__init__(model, clauses)
        self._opposite: Callable[[], ClauseGroup] | None = opposite

    def iff(self, indicator: Literal) -> _ReifiableClauseGroup:
        if self._opposite is None or not self._clauses:
            return super().iff(indicator)
        if not isinstance(indicator, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, indicator)

        def build() -> ClauseGroup:
            opposite = self._opposite
            if opposite is None:
                return ClauseGroup.iff(self, indicator)._realize()
            return self.only_if(indicator) & opposite().only_if(~indicator)

        return _ReifiableClauseGroup(self._model, build, lambda: self.iff(~indicator)._realize())

    def extend(self, other, *, inplace: bool = False) -> ClauseGroup:
        super().extend(other, inplace=inplace)
        self._opposite = None
        return self


def _selected_bounds(model, items, op, rhs):
    """Bounds on ``rhs`` shared by all items, for ``items[i] op rhs`` and any ``i``.

    The guarded branches only propagate once the index is known. Without it,
    all items being at least k still forces rhs to be at least k. Aligned
    binary integers share single bits instead. Call only during lowering.
    """

    def physical(x):
        x = x._lowering_integer() if type(x) is IntVar else x
        return x.lb if isinstance(x, IntVar) and x.lb == x.ub else x

    items, rhs = [physical(x) for x in items], physical(rhs)
    variables = [x for x in (rhs, *items) if not isinstance(x, int)]
    if isinstance(rhs, int) or any(type(x) is not IntVar for x in variables):
        return []
    clauses = []

    def add(row):
        dims = {
            model._lit_to_dimacs(x) if isinstance(x, Literal) else x for x in row if x is not False
        }
        if not any(x is True for x in row) and not any(-dim in dims for dim in dims):
            clauses.append(Clause._from_dimacs_trusted(model, tuple(sorted(dims))))

    encodings = {x.encoding for x in variables}
    if encodings == {"binary"}:
        width = len(rhs._binary_view)
        if op != "==" or any(
            not 0 <= x - rhs.lb < 1 << width if isinstance(x, int) else x.lb != rhs.lb
            for x in items
        ):
            return []

        def bit(x, j, positive):
            if isinstance(x, int):
                return bool((x - rhs.lb) >> j & 1) == positive
            if j >= len(x._binary_view):
                return not positive
            return x._binary_view[j] if positive else -x._binary_view[j]

        for j in range(width):
            for value in (True, False):
                add([*(bit(x, j, not value) for x in items), bit(rhs, j, value)])
        return clauses
    if encodings != {"order"}:
        return []

    def at_least(x, k, positive):
        lo, hi = (x, x) if isinstance(x, int) else (x.lb, x.ub)
        if k <= lo or k > hi:
            return (k <= lo) == positive
        return x >= k if positive else x < k

    def link(k, target, upward):
        add([at_least(x, k, not upward) for x in items] + [at_least(rhs, target, upward)])

    lows = [x if isinstance(x, int) else x.lb for x in items]
    highs = [x if isinstance(x, int) else x.ub for x in items]
    if op in ("==", "<=", "<"):
        gap = int(op == "<")
        for k in range(max(min(lows), rhs.lb + 1 - gap), min(min(highs), rhs.ub + 1 - gap) + 1):
            link(k, k + gap, True)
    if op in ("==", ">=", ">"):
        gap = int(op == ">")
        for k in range(max(max(lows) + 1, rhs.lb + gap), min(max(highs) + 1, rhs.ub + gap) + 1):
            link(k, k - gap, False)
    return clauses


class _IndexedInt:
    """Shared deferred comparisons for integer-valued array lookups."""

    __slots__ = ()

    _comparison_label: ClassVar[str]
    _index_var: IntVar
    _model: Model

    __bool__ = _no_truth_value

    def _item_at(self, index: int) -> int | IntVar:
        raise NotImplementedError

    def _evaluate_comparator(self, op: str, rhs) -> ClauseGroup:
        if not (isinstance(rhs, IntVar) or isinstance(rhs, int) and not isinstance(rhs, bool)):
            raise TypeError(
                f"{self._comparison_label} comparison does not support RHS {type(rhs)!r}"
            )

        def build(operation: str) -> ClauseGroup:
            if isinstance(rhs, IntVar):
                _ensure_same_model_pair_fast(self, rhs)
            clauses: list[Clause | Sequence[int]] = []
            idx = self._index_var._physical_integer()
            compare = _INTEGER_COMPARISONS[operation]
            for k in range(idx.lb, idx.ub + 1):
                branch = compare(self._item_at(k), rhs)
                if isinstance(branch, bool):
                    if not branch:
                        clauses.extend(self._model._as_clausegroup(idx != k)._enforcement_rows())
                    continue
                condition = idx == k
                if isinstance(branch, PBConstraint):
                    clauses.extend(branch.only_if(condition)._compile_clauses()._enforcement_rows())
                else:
                    clauses.extend(
                        self._model._as_clausegroup(branch).only_if(condition)._enforcement_rows()
                    )
            if isinstance(rhs, IntVar):
                items = [self._item_at(k) for k in range(idx.lb, idx.ub + 1)]
                clauses.extend(_selected_bounds(self._model, items, operation, rhs))
            return ClauseGroup(self._model, clauses)

        return SemanticGlobal(
            self._model, lambda: build(op), lambda: build(_NEGATED_COMPARISONS[op])
        )

    def __le__(self, rhs):
        return self._evaluate_comparator("<=", rhs)

    def __lt__(self, rhs):
        return self._evaluate_comparator("<", rhs)

    def __ge__(self, rhs):
        return self._evaluate_comparator(">=", rhs)

    def __gt__(self, rhs):
        return self._evaluate_comparator(">", rhs)

    def __eq__(self, rhs):
        return self._evaluate_comparator("==", rhs)

    def __ne__(self, rhs):
        return self._evaluate_comparator("!=", rhs)


class _MultiplexerInt(_IndexedInt):
    """Constant-array lookup whose positions start at the index's lower bound."""

    __slots__ = ("_model", "_array", "_index_var")
    _comparison_label = "Multiplexer"

    def __init__(self, model: "Model", array: Sequence[int], index_var: "IntVar"):
        self._model = model
        if any(isinstance(v, bool) or not isinstance(v, int) for v in array):
            raise TypeError("Multiplexer array must contain integer constants.")
        self._array = tuple(int(v) for v in array)
        self._index_var = index_var

    def _evaluate_comparator(self, op: str, rhs) -> ClauseGroup:
        if isinstance(rhs, int) and not isinstance(rhs, bool):
            compare = _INTEGER_COMPARISONS[op]

            def build():
                index = self._index_var._physical_integer()
                positions = range(index.lb, index.ub + 1)
                runs = _integer_runs(k for k in positions if compare(self._item_at(k), rhs))
                return index._allowed_runs(runs)._realize()

            return DeferredClauseGroup(self._model, build, semantic_deferred=True)
        return super()._evaluate_comparator(op, rhs)

    def _item_at(self, index: int) -> int:
        return self._array[index - self._index_var.lb]


class _VectorElementInt(_IndexedInt):
    """Integer-vector lookup using zero-based positions."""

    __slots__ = ("_model", "_items", "_index_var")
    _comparison_label = "Vector element"

    def __init__(self, model: "Model", items: Sequence["IntVar"], index_var: "IntVar"):
        self._model = model
        self._items = tuple(items)
        self._index_var = index_var

    def _item_at(self, index: int) -> "IntVar":
        return self._items[index]


class _VectorElementBool(_BooleanComposition):
    """A Boolean lookup over the index's existing threshold bits."""

    __slots__ = ("_items", "_index_var", "_expected")

    def __init__(self, model, items, index, expected=True):
        self._items = tuple(items)
        self._index_var = index
        self._expected = expected
        super().__init__(
            model,
            lambda: self._branch_group(expected),
            lambda: self._branch_group(not expected),
            iff_builder=self._equivalence,
        )

    def _equivalence(self, flag):
        flag = flag if self._expected else ~flag
        group = self._branch_group(True).only_if(flag) & self._branch_group(False).only_if(~flag)
        index = self._index_var._physical_integer()
        items = self._items[index.lb : index.ub + 1]
        if len(items) > 1:
            # Consensus clauses propagate the output when all entries agree.
            group &= ClauseGroup(
                self._model,
                [
                    Clause(self._model, [*(~x for x in items), flag]),
                    Clause(self._model, [*items, ~flag]),
                ],
            )
        return group

    def _branch_group(self, expected):
        clauses = []
        index = self._index_var._physical_integer()
        for value in range(index.lb, index.ub + 1):
            guard = [~atom for atom in index._exact_value_atoms(value)]
            selected = self._items[value]
            clauses.append(Clause(self._model, [*guard, selected if expected else ~selected]))
        return ClauseGroup(self._model, clauses)

    def _compare_constant(self, other, equal):
        if isinstance(other, bool) or not isinstance(other, int):
            raise TypeError("Use .iff(literal) to relate a Boolean lookup to a literal.")
        if other not in (0, 1):
            return _deferred_constant_constraint(self._model, not equal)
        expected = self._expected if bool(other) == equal else not self._expected
        return _VectorElementBool(self._model, self._items, self._index_var, expected)

    def __eq__(self, other):
        return self._compare_constant(other, True)

    def __ne__(self, other):
        return self._compare_constant(other, False)

    def __invert__(self):
        return _VectorElementBool(self._model, self._items, self._index_var, not self._expected)


class IntVar:
    """Bounded integer variable with order or binary primary encoding.

    The domain is ``[lb, ub]`` and includes both bounds.
    """

    __slots__ = (
        "_model",
        "name",
        "lb",
        "ub",
        "_stored_threshold_lits",
        "_declaration_id",
        "_encoding_pending",
        "_compact_owner",
        "_offset_source",
        "_offset_delta",
        "_lazy_predicates",
        "_eq_lits",
        "_cmp_cache",
        "_is_view",
        "_stored_binary_view",
        "_binary_primary",
        "_encoding_source",
        "_binary_comparisons",
    )

    __bool__ = _no_truth_value

    def __init__(self, model: "Model", name: str, lb: int, ub: int, *, lazy=False):
        if (
            isinstance(lb, bool)
            or isinstance(ub, bool)
            or not isinstance(lb, int)
            or not isinstance(ub, int)
        ):
            raise TypeError("lb and ub must be ints")
        if ub < lb:
            raise ValueError("Int domain must satisfy lb <= ub")
        count = ub - lb
        self._initialize(model, name, lb, ub, [], is_view=False)
        if not count:
            return
        binary = model._binary_min_domain is not None and count + 1 >= model._binary_min_domain
        if lazy:
            self._binary_primary = binary
            self._encoding_pending = True
            model._pending_integer_encodings[id(self)] = self
        else:
            self._allocate_encoding(model, name, lb, ub, binary)

    @property
    def _threshold_lits(self):
        if self._offset_source is not None:
            owner = self._physical_integer()
            if (owner.lb, owner.ub) == (self.lb, self.ub):
                return owner._threshold_lits
        if self._compact_owner is not None or self._offset_source is not None:
            raise RuntimeError("Threshold access requires the physical integer owner.")
        if self._encoding_pending:
            self._materialize_encoding()
        return self._stored_threshold_lits

    @_threshold_lits.setter
    def _threshold_lits(self, value):
        self._stored_threshold_lits = value

    @property
    def _binary_view(self):
        if self._offset_source is not None:
            owner = self._physical_integer()
            if (owner.lb, owner.ub) == (self.lb, self.ub):
                return owner._encoding_owner()._binary_view
        if self._compact_owner is not None or self._offset_source is not None:
            raise RuntimeError("Binary access requires the physical integer owner.")
        if self._encoding_pending:
            self._materialize_encoding()
        return self._stored_binary_view

    @_binary_view.setter
    def _binary_view(self, value):
        self._stored_binary_view = value

    def _select_compact_encoding(self, lo, hi):
        """Commit a proven narrower interval before any primary bits escape.

        The original IntVar remains the public owner of its declared domain.
        The physical owner is private and can use a different encoding policy.
        Once selected it is immutable, including across incremental batches.
        """
        if not self._encoding_pending or (lo, hi) == (self.lb, self.ub):
            return False
        if not self.lb <= lo <= hi <= self.ub:
            raise ValueError("compact domain must be contained in declared domain")
        model = self._model
        model._require_compilation("compact integer allocation")
        name = model._reserve_name(None)
        model._reserve_container_name(name)
        owner = IntVar(model, name, lo, hi)
        self._compact_owner = owner
        self._encoding_pending = False
        model._pending_integer_encodings.pop(id(self), None)
        return True

    def _physical_integer(self):
        """Return the single physical value representation.

        A compressed owner is immutable. Offset aliases share its bits,
        rather than allocating a second copy of the declared interval.
        """
        if self._compact_owner is not None:
            return self._compact_owner
        if self._offset_source is not None:
            source = self._offset_source._physical_integer()
            owner = IntVar.__new__(IntVar)
            owner._initialize_offset(source, self._offset_delta, self.name, physical=True)
            self._compact_owner = owner
            return owner
        return self

    def _lowering_integer(self):
        """Commit the selected owner for a native encoder.

        Call only during lowering or deliberate physical clause inspection,
        never while building a semantic descriptor.
        """
        owner = self._physical_integer()
        owner._materialize_encoding()
        return owner

    def _materialize_encoding(self):
        """Allocate a still-pending primary representation exactly once."""
        if not self._encoding_pending:
            return
        model = self._model
        model._require_compilation("primary integer materialization")
        self._encoding_pending = False
        self._allocate_encoding(model, self.name, self.lb, self.ub, self._binary_primary)
        model._pending_integer_encodings.pop(id(self), None)

    def _allocate_encoding(self, model, name, lb, ub, binary):
        model._require_compilation("primary integer allocation")
        count = ub - lb
        if binary:
            self._threshold_lits = _binary_integer.NoOrderThresholds()
            _binary_integer.initialize(self)
            return
        start = model._next_id
        if model._inc_state.bound:
            start = max(start, int(model._inc_state.ip_next_vid) + 1)
        thresholds = ThresholdLiterals(model, name, start, count)
        self._threshold_lits = thresholds
        model._reserve_literal_ids_up_to(start + count - 1)
        model._intvar_threshold_owner_by_litid.add(self)
        self._add_domain_constraints()

    def _initialize(
        self,
        model: "Model",
        name: str,
        lb: int,
        ub: int,
        thresholds: Sequence[Literal],
        *,
        is_view: bool,
    ) -> None:
        self._model = model
        self.name = name
        self.lb = lb
        self.ub = ub
        # Only Model.int assigns a declaration ID. Views, constants and
        # private encoding owners do not introduce new logical variables.
        self._declaration_id = 0
        self._encoding_pending = False
        self._compact_owner = None
        self._offset_source = None
        self._offset_delta = 0
        self._lazy_predicates = None
        self._threshold_lits = thresholds
        self._is_view = is_view
        self._binary_primary = False
        self._encoding_source: IntVar | None = None
        self._binary_view: tuple[int, ...] | None = None
        self._eq_lits: dict[int, Literal] = {}
        self._cmp_cache: dict[tuple[str, int] | tuple[str, int, int], Literal] = {}
        self._binary_comparisons = None

    def _threshold_ids(self) -> Sequence[int]:
        bits = self._threshold_lits
        if isinstance(bits, ThresholdLiterals):
            return range(bits.start, bits.start + len(bits))
        return [self._model._lit_to_dimacs(lit) for lit in bits]

    @property
    def encoding(self) -> str:
        """Primary representation: ``order`` or ``binary``."""
        if self._offset_source is not None:
            return self._offset_source.encoding
        if self._compact_owner is not None:
            return self._compact_owner.encoding
        return "binary" if self._binary_primary else "order"

    def _decode(self, assignment):
        return assignment._decode_integer(self)

    def _value_literals(self):
        physical = self._physical_integer() if type(self) is IntVar else self
        if physical is not self:
            return physical._value_literals()
        if self._binary_primary:
            return [self._model._dimacs_to_lit(bit) for bit in self._binary_view]
        return self._threshold_lits

    def _register_value_definition(self, definition):
        physical = self._physical_integer()
        if physical is not self:
            return physical._register_value_definition(definition)
        literals = self._value_literals()
        for literal in literals if self._binary_primary else literals[:1]:
            self._model._register_literal_definition(literal, definition)

    def _get_binary_view(self) -> tuple[int, ...]:
        if self._offset_source is not None:
            owner = self._physical_integer()
            if (owner.lb, owner.ub) == (self.lb, self.ub):
                return owner._get_binary_view()
        if self._compact_owner is not None or self._offset_source is not None:
            raise RuntimeError("Binary offset access requires the physical integer owner.")
        self._binary_view = _binary_view_for(self._encoding_owner())
        return self._binary_view

    def _encoding_owner(self) -> "IntVar":
        # Owner identity is semantic metadata; it must not allocate a
        # pending primary representation just to answer a readiness query.
        if self._offset_source is not None:
            return self._offset_source._encoding_owner()
        if self._compact_owner is not None:
            return self._compact_owner._encoding_owner()
        if self._encoding_pending:
            return self
        if self._binary_primary:
            return self if self._encoding_source is None else self._encoding_source
        if (
            self._is_view
            and isinstance(self._threshold_lits, ThresholdLiterals)
            and len(self._threshold_lits)
        ):
            return self._model._intvar_threshold_owner_by_litid[self._threshold_lits.start][0]
        return self

    @classmethod
    def _from_offset(cls, source: "IntVar", offset: int, name: str) -> "IntVar":
        model = source._model
        model._reserve_container_name(name)
        out = cls.__new__(cls)
        out._initialize_offset(source, offset, name)
        return out

    def _initialize_offset(self, source, offset, name, *, physical=False):
        # Compose symbolic offsets at construction. Long chains of named
        # aliases must not recurse through encoding, predicates or decoding.
        if not physical:
            while type(source) is IntVar and source._offset_source is not None:
                offset += source._offset_delta
                source = source._offset_source
        if not physical and (
            getattr(source, "_ready", True) is False
            or (
                type(source) is IntVar
                and (
                    source._encoding_pending
                    or source._compact_owner is not None
                    or source._offset_source is not None
                )
            )
        ):
            self._initialize(
                source._model, name, source.lb + offset, source.ub + offset, [], is_view=True
            )
            self._offset_source, self._offset_delta = source, offset
            self._binary_primary = source.encoding == "binary"
            return
        self._initialize(
            source._model,
            name,
            source.lb + offset,
            source.ub + offset,
            source._threshold_lits,
            is_view=True,
        )
        if source._binary_primary:
            self._binary_primary = True
            self._binary_view = source._binary_view
            self._encoding_source = source._encoding_owner()

    @classmethod
    def _from_bool(cls, literal: Literal) -> "IntVar":
        """Interpret a literal as 0/1 without allocating or registering bits.

        Ownership belongs to the original integer, if any. In particular,
        polarity-blind threshold ownership must never describe a negated view.
        Equality indicators of views must preserve ownership for the same reason.
        """
        out = cls.__new__(cls)
        label = literal.name if literal.polarity else f"~{literal.name}"
        out._initialize(
            literal._model,
            f"as_int({label})",
            0,
            1,
            [literal],
            is_view=True,
        )
        return out

    def _add_domain_constraints(self) -> None:
        # Prefix-true unary encoding over (span - 1) bits.
        ts = self._threshold_lits
        if isinstance(ts, ThresholdLiterals):
            self._model._hard.extend(
                Clause._from_dimacs_trusted(self._model, (-(ts.start + i + 1), ts.start + i))
                for i in range(len(ts) - 1)
            )
        else:
            for i in range(len(ts) - 1):
                self._model._hard.append(Clause(self._model, [~ts[i + 1], ts[i]]))

    def _span(self) -> int:
        return self.ub - self.lb + 1

    def lower_bound(self) -> int:
        """Return the current static lower bound of the integer domain.

        The modeling layer uses closed domains ``[lb, ub]``, so this returns
        ``lb`` exactly.
        """
        return self.lb

    def upper_bound(self) -> int:
        """Return the current static upper bound (inclusive) of the integer domain."""
        return self.ub

    def _as_pbexpr(self) -> PBExpr:
        if self._offset_source is not None:
            return self._offset_source._as_pbexpr() + self._offset_delta
        if self._compact_owner is not None:
            return self._compact_owner._as_pbexpr()
        if self._binary_primary:
            return _binary_integer.as_pbexpr(self)
        # Ladder/order encoding: sum(threshold bits) == (value - lb).
        # To keep true integer arithmetic in mixed PB expressions, we carry
        # the hidden lower-bound offset internally as a PBExpr constant.
        bits = self._threshold_lits
        terms = [Term(1, lit) for lit in bits]
        if isinstance(bits, ThresholdLiterals):
            # Reserved ladder IDs are distinct and all coefficients are one.
            # No duplicate collapse or maximum-ID scan is needed.
            return PBExpr._from_terms_trusted(
                self._model,
                terms,
                self.lb,
                literal_ceiling=bits.start + len(bits) - 1 if len(bits) else 0,
            )
        return PBExpr(self._model, terms, self.lb)

    def __neg__(self):
        return -1 * self

    def __abs__(self):
        return AbsExpr(self)

    def __mul__(self, other):
        if isinstance(other, (Literal, Term, PBExpr, IntVar, _LazyIntExpr)):
            raise _nonlinear_error(self, other)
        if isinstance(other, int) and not isinstance(other, bool):
            if other == 0:
                return PBExpr(self._model, [], 0)
            expr = PBExpr.from_item(self)
            return expr * other
        raise TypeError("Only integer scaling is supported for Int")

    def __rmul__(self, other):
        return self.__mul__(other)

    def __add__(self, other):
        return PBExpr.from_item(self).__add__(other)

    def __radd__(self, other):
        return PBExpr.from_item(other).__add__(PBExpr.from_item(self))

    def __sub__(self, other):
        return PBExpr.from_item(self).__sub__(other)

    def __rsub__(self, other):
        return PBExpr.from_item(other).__sub__(PBExpr.from_item(self))

    def __floordiv__(self, divisor: int):
        """Return a lazy derived integer expression for ``self // divisor``.

        Realization is delegated to :meth:`Model.floor_div` when the result is
        actually used in a compiled constraint/PB expression.
        """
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
        """Return a lazy derived integer expression for ``self * factor``.

        The expression is built by :meth:`Model.scale` when it is used.
        """
        if isinstance(factor, bool):
            raise ValueError("Scale factor must be strictly positive.")
        if not isinstance(factor, int):
            raise TypeError("Scale factor must be an integer.")
        if factor == 0:
            raise ValueError("Scale factor must be nonzero.")
        return ScaleExpr(self, factor)

    def __mod__(self, divisor: int):
        return _LazyIntExpr.__mod__(self, divisor)

    def __pow__(self, exponent):
        return self._model.power(self, exponent)

    def __rmatmul__(self, array: Sequence[int]) -> "_MultiplexerInt":
        """Create a lazy element-constraint descriptor for ``array @ int_var``.

        The left operand must be a sequence of integer constants whose length
        covers the integer variable domain. Array position ``i`` corresponds to
        domain value ``lb + i``.
        """
        if not isinstance(array, Sequence) or isinstance(array, (str, bytes)):
            raise TypeError("Multiplexer operator (@) requires a sequence of ints on the left.")
        if self.lb < 0:
            raise ValueError("Multiplexer currently requires IntVar.lb >= 0.")
        if len(array) < (self.ub - self.lb + 1):
            raise ValueError(
                f"Array length {len(array)} does not cover IntVar domain [{self.lb}, {self.ub}]."
            )
        vals = list(array[: (self.ub - self.lb + 1)])
        if any(isinstance(v, bool) or not isinstance(v, int) for v in vals):
            raise TypeError("Multiplexer array must contain integer constants.")
        return _MultiplexerInt(self._model, vals, self)

    def piecewise(self, *, base_value: int, steps: Mapping[int, int]) -> PBExpr:
        """Return a lazy PB expression for a step function of this integer variable.

        ``steps`` maps thresholds to the new function value active for all
        assignments ``self >= threshold``.

        Example:
            ``x.piecewise(base_value=10, steps={10: 25, 50: 100})``

        The returned :class:`PBExpr` creates no variables or clauses until it is
        used in a constraint. Negative changes are handled during PB encoding.
        """
        if isinstance(base_value, bool) or not isinstance(base_value, int):
            raise TypeError("piecewise() requires integer base_value")
        if not isinstance(steps, Mapping):
            raise TypeError("piecewise() requires a mapping for steps")

        # Validate and sort user-provided step points.
        norm_steps: list[tuple[int, int]] = []
        for k, v in steps.items():
            if isinstance(k, bool) or not isinstance(k, int):
                raise TypeError("piecewise() step thresholds must be integers")
            if isinstance(v, bool) or not isinstance(v, int):
                raise TypeError("piecewise() step values must be integers")
            norm_steps.append((k, v))
        norm_steps.sort(key=lambda kv: kv[0])

        current = int(base_value)
        # Fold steps that are always active over the full domain into the base.
        i = 0
        while i < len(norm_steps) and norm_steps[i][0] <= self.lb:
            current = norm_steps[i][1]
            i += 1

        base = current
        terms = []
        # Accumulate once: immutable PBExpr addition copies the growing
        # expression and would make a long step table quadratic.
        for threshold, new_value in norm_steps[i:]:
            if threshold > self.ub:
                break  # all subsequent thresholds are outside the domain too
            delta = int(new_value) - current
            if delta != 0:
                terms.append(Term(delta, self.__ge__(threshold)))
            current = int(new_value)

        return PBExpr(self._model, terms, base)

    def _lazy_predicate(self, kind, value):
        """Reserve a stable public literal without choosing any encoding bits."""
        key = (kind, value)
        cache = self._lazy_predicates
        if cache is not None and key in cache:
            return cache[key]
        if not self._encoding_pending and self._compact_owner is None:
            return None
        model = self._model
        if kind == "ge":
            literal = model._predicate_bool(lambda result: result[self] >= value)
        else:
            literal = model._predicate_bool(lambda result: result[self] == value)
        if cache is None:
            cache = self._lazy_predicates = {}
        cache[key] = literal
        if kind == "eq" and not self._is_view:
            model._intvar_eq_owner_by_litid[model._lit_to_dimacs(literal)] = (self, int(value))

        def definition():
            owner = self._physical_integer()
            owner._materialize_encoding()
            if kind == "ge":
                if owner is self:
                    native = (
                        _binary_integer.comparison(self, ">=", value)
                        if self._binary_primary
                        else self._threshold_lits[value - self.lb - 1]
                    )
                else:
                    native = owner >= value
                return model._equiv_literals_group(literal, native)
            dim = model._lit_to_dimacs(literal)
            if value < owner.lb or value > owner.ub:
                return ClauseGroup._from_dimacs_trusted(model, ((-dim,),))
            atoms = owner._exact_value_dims(value)
            return ClauseGroup._from_dimacs_trusted(
                model, [*((-dim, atom) for atom in atoms), (dim, *(-atom for atom in atoms))]
            )

        model._register_literal_definition(
            literal, DeferredClauseGroup(model, definition, semantic_deferred=True)
        )
        semantic = model._semantic
        if hasattr(semantic, "register_predicate"):
            semantic.register_predicate(self, kind, value, literal.id)
        return literal

    def _cmp_lit(self, tag: str, value: int) -> Literal:
        if self._offset_source is not None:
            return self._offset_source._cmp_lit(tag, value - self._offset_delta)
        lazy = (
            self._encoding_pending
            or self._compact_owner is not None
            or self._lazy_predicates is not None
        )
        if self._binary_primary and not lazy:
            return _binary_integer.comparison(self, tag, value)
        if tag not in ("<", "<=", ">", ">="):
            raise ValueError(f"Unknown comparison tag {tag!r}")

        # All four comparisons select one threshold or its complement.
        # The ladder already caches the literal pair for each threshold.
        cut = value + (tag in ("<=", ">"))
        positive = tag in (">=", ">")
        if cut <= self.lb or cut > self.ub:
            return self._model._get_bool_constant_literal((cut <= self.lb) == positive)
        literal = self._lazy_predicate("ge", cut) if lazy else None
        if literal is None:
            literal = (
                _binary_integer.comparison(self, ">=", cut)
                if self._binary_primary
                else self._threshold_lits[cut - self.lb - 1]
            )
        return literal if positive else ~literal

    def _neq_indicator(self, other: "IntVar") -> Literal:
        return ~self._eq_indicator(other)

    def _order_implications(self, other: "IntVar", shift: int = 0) -> ClauseGroup:
        """Encode self <= other + shift, skipping constant threshold regions."""
        left = self._physical_integer() if type(self) is IntVar else self
        right = other._physical_integer() if type(other) is IntVar else other
        if left is not self or right is not other:
            return left._order_implications(right, shift)
        if self._binary_primary or other._binary_primary:
            group = _binary_integer.order_relation(self, other, shift)
            if group is None:
                group = self._model._compile_pb_compare(
                    PBExpr.from_item(self), "<=", PBExpr.from_item(other) + shift
                )
            return group
        return self._ladder_order_implications(other, shift)

    def _ladder_order_implications(
        self, other: "IntVar", shift: int = 0, *, domains=None
    ) -> ClauseGroup:
        """Shared order comparison over primary ladders or complete binary views.

        ``domains`` are narrower bounds of two physical owners, which the
        caller enforces.
        """
        left = self._physical_integer() if type(self) is IntVar else self
        right = other._physical_integer() if type(other) is IntVar else other
        if left is not self or right is not other:
            return left._order_implications(right, shift)
        left_bits, right_bits = self._threshold_lits, other._threshold_lits
        if left_bits is right_bits:
            return ClauseGroup._from_dimacs_trusted(
                self._model, () if self.lb <= other.lb + shift else ((),)
            )
        x, y = domains or (self, other)
        a, b = (x.lb, x.ub) if x is self else (x.lo, x.hi)
        c, d = (y.lb, y.ub) if y is other else (y.lo, y.hi)
        window = order_window(a, b, c, d, shift)
        if (
            not self._binary_primary
            and not other._binary_primary
            and isinstance(left_bits, ThresholdLiterals)
            and isinstance(right_bits, ThresholdLiterals)
        ):
            # Both ladders are contiguous reserved ID ranges. Resolve their
            # bases once instead of looking up the physical owner per cut.
            a = left_bits.start - self.lb - 1
            b = right_bits.start - other.lb - 1
            return ClauseGroup._from_dimacs_trusted(
                self._model, ladder_implications(window, lambda v: a + v, lambda v: b + v, shift)
            )

        def threshold_id(x, value):
            if x._binary_primary:
                return x._model._lit_to_dimacs(x >= value)
            bits = x._threshold_lits
            index = value - x.lb - 1
            return (
                bits.start + index
                if isinstance(bits, ThresholdLiterals)
                else x._model._lit_to_dimacs(bits[index])
            )

        return ClauseGroup._from_dimacs_trusted(
            self._model,
            ladder_implications(
                window, lambda v: threshold_id(self, v), lambda v: threshold_id(other, v), shift
            ),
        )

    def _exact_value_dims(self, value: int) -> tuple[int, ...]:
        """The exact-value conjunction as signed IDs, without temporary literals."""
        if (
            type(self) is IntVar
            and self._offset_source is None
            and self._compact_owner is None
            and not self._encoding_pending
            and self.lb <= value <= self.ub
        ):
            if self._binary_primary and not _binary_integer.ladder_ready(self):
                return tuple(
                    bit if (value - self.lb) & (1 << i) else -bit
                    for i, bit in enumerate(self._binary_view)
                )
            if not self._binary_primary and isinstance(self._threshold_lits, ThresholdLiterals):
                start = self._threshold_lits.start
                k = value - self.lb
                return ((start + k - 1,) if k else ()) + (
                    (-(start + k),) if value < self.ub else ()
                )
        # Views, compact owners and existing binary ladders retain their
        # original semantics and definition dependencies.
        return tuple(self._model._lit_to_dimacs(atom) for atom in self._exact_value_atoms(value))

    def _exact_value_atoms(self, value: int) -> list[Literal]:
        # Compact exact-value pattern over the ladder bits (at most 2 literals,
        # except span=1 where the only value is tautologically true).
        if value < self.lb or value > self.ub:
            raise ValueError(f"value {value} is outside domain [{self.lb}, {self.ub}]")
        if self._offset_source is not None:
            return self._offset_source._exact_value_atoms(value - self._offset_delta)
        if self._compact_owner is not None:
            owner = self._compact_owner
            if not owner.lb <= value <= owner.ub:
                return [self._model._get_bool_constant_literal(False)]
            return owner._exact_value_atoms(value)
        if self._encoding_pending:
            # The exact scalar signal can exist independently of primary bits.
            return [self == value]
        if self._binary_primary:
            if _binary_integer.ladder_ready(self):
                return ([self >= value] if value > self.lb else []) + (
                    [self < value + 1] if value < self.ub else []
                )
            bits = self._binary_view
            assert bits is not None
            return [
                self._model._dimacs_to_lit(bit if (value - self.lb) & (1 << i) else -bit)
                for i, bit in enumerate(bits)
            ]
        span = self._span()
        if span == 1:
            return []
        k = value - self.lb
        ts = self._threshold_lits
        if k == 0:
            return [~ts[0]]
        if k == span - 1:
            return [ts[k - 1]]
        return [ts[k - 1], ~ts[k]]

    def forbid_value(self, value: int) -> Clause:
        """Return a clause forbidding a single value from the domain.

        This exploits the ladder \"cliff\" representation of exact values and
        compiles to a tiny clause (typically binary, unit on boundaries).
        """
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("forbid_value() requires an integer value")
        m = self._model
        if value < self.lb or value > self.ub:
            # Tautological no-op outside the declared domain.
            return Clause(m, [m._get_bool_constant_literal(True)])
        atoms = self._exact_value_atoms(value)
        if not atoms:
            # Singleton domain and forbidding the only value -> contradiction.
            return Clause(m, [])
        return Clause(m, [~lit for lit in atoms])

    def forbid_interval(self, start: int, end: int) -> Clause:
        """Return a clause forbidding all values in the closed interval ``[start, end]``.

        The interval is clipped to the declared integer domain. The resulting
        clause is typically binary, but can collapse to a unit clause, a
        tautology, or a contradiction at boundaries.
        """
        if isinstance(start, bool) or not isinstance(start, int):
            raise TypeError("forbid_interval() requires integer start")
        if isinstance(end, bool) or not isinstance(end, int):
            raise TypeError("forbid_interval() requires integer end")
        m = self._model
        if end < start:
            return Clause(m, [m._get_bool_constant_literal(True)])

        lo = max(start, self.lb)
        hi = min(end, self.ub)
        if hi < lo:
            return Clause(m, [m._get_bool_constant_literal(True)])
        if lo == self.lb and hi == self.ub:
            return Clause(m, [])

        if lo == self.lb:
            return Clause(m, [self >= hi + 1])
        if hi == self.ub:
            return Clause(m, [self < lo])
        return Clause(m, [self < lo, self >= hi + 1])

    def is_in(self, values: Iterable[int]) -> ClauseGroup:
        """Return membership in integer values, encoded using interval gaps.

        Values outside this variable's domain are ignored. The returned
        constraint supports conditional enforcement and reification.
        """
        if isinstance(values, range) and abs(values.step) == 1:
            if values.step > 0:
                lo, hi = values.start, values.stop - 1
            else:
                lo, hi = values.stop + 1, values.start
            lo, hi = max(lo, self.lb), min(hi, self.ub)
            return self._allowed_runs([(lo, hi)] if lo <= hi else [])
        values = tuple(values)
        if any(isinstance(v, bool) or not isinstance(v, Integral) for v in values):
            raise TypeError("Integer membership requires integer values.")
        return self._allowed_values(int(v) for v in values if self.lb <= v <= self.ub)

    def _allowed_values(self, values: Iterable[int]) -> _ReifiableClauseGroup:
        """Encode membership in validated domain values using forbidden runs."""
        return self._allowed_runs(_integer_runs(sorted(set(values))))

    def _allowed_runs(self, runs: Sequence[tuple[int, int]]) -> _ReifiableClauseGroup:
        gaps = []
        start = self.lb
        for lo, hi in runs:
            if start < lo:
                gaps.append((start, lo - 1))
            start = hi + 1
        if start <= self.ub:
            gaps.append((start, self.ub))

        def exclude(intervals):
            model = self._model
            owner = self._lowering_integer() if type(self) is IntVar else self
            realized = model._realized_literal_defs
            clauses = []
            for lo, hi in intervals:
                predicate = None
                if type(self) is IntVar and self.lb < lo <= hi < self.ub:
                    if lo == hi:
                        cached = self._eq_lits.get(lo)
                        if cached is not None and not self._binary_primary:
                            predicate = cached
                    else:
                        predicate = self._cmp_cache.get(("in_range", lo, hi))
                # Reuse the reverse implication of an exact interval
                # definition without bringing any new definition into CNF.
                if predicate is not None and predicate.id in realized:
                    clauses.append(Clause(model, [~predicate]))
                else:
                    clauses.append(owner.forbid_interval(lo, hi))
            return ClauseGroup(model, clauses)

        facts = GlobalFacts()
        if (
            type(self) is IntVar
            and not self._is_view
            and not self._model._semantic.active
            and sum(hi - lo + 1 for lo, hi in runs) <= 256
        ):
            facts = GlobalFacts(
                relations=(((self,), tuple((v,) for lo, hi in runs for v in range(lo, hi + 1))),)
            )
        return SemanticGlobal(
            self._model, lambda: exclude(gaps), lambda: exclude(runs), facts=facts
        )

    def in_range(self, start: int, end: int) -> Literal:
        """Return a lazy indicator literal for inclusive membership ``start <= x <= end``.

        Helper clauses are registered lazily and are added only when the literal
        is used in a model constraint, export, or solve.
        """
        if isinstance(start, bool) or not isinstance(start, int):
            raise TypeError("in_range() requires integer start")
        if isinstance(end, bool) or not isinstance(end, int):
            raise TypeError("in_range() requires integer end")
        m = self._model

        # Empty requested range.
        if end < start:
            return m._get_bool_constant_literal(False)

        # Clip against domain [lb, ub].
        lo = max(start, self.lb)
        hi = min(end, self.ub)
        if hi < lo:
            return m._get_bool_constant_literal(False)
        if lo == self.lb and hi == self.ub:
            return m._get_bool_constant_literal(True)

        # Common reductions.
        if lo == hi:
            return self == lo
        if lo == self.lb:
            return self <= hi
        if hi == self.ub:
            return self >= lo

        key = ("in_range", lo, hi)
        cache = self._cmp_cache
        if key in cache:
            return cache[key]

        if self._offset_source is not None:
            return self._offset_source.in_range(lo - self._offset_delta, hi - self._offset_delta)
        if self._is_view:
            owner = self._encoding_owner()
            if owner is not self:
                offset = owner.lb - self.lb
                predicate = owner.in_range(lo + offset, hi + offset)
                cache[key] = predicate
                return predicate

        b = m._predicate_bool(lambda result: lo <= result[self] <= hi, f"{self.name}∈[{lo},{hi}]")
        ge_lo = self.__ge__(lo)
        ge_hi1 = self.__ge__(hi + 1)

        # b <-> (ge_lo AND ~ge_hi1)
        # constant-folding happens naturally through ge_* simplifications above,
        # but the interior case here should be non-constant by construction.
        group = ClauseGroup(
            m,
            [
                Clause(m, [~b, ge_lo]),
                Clause(m, [~b, ~ge_hi1]),
                Clause(m, [~ge_lo, ge_hi1, b]),
            ],
        )
        m._register_literal_definition(b, group)
        cache[key] = b
        return b

    def distance_at_most(self, other: "IntVar", max_distance: int) -> ClauseGroup:
        """Return a constraint enforcing ``|self - other| <= max_distance``.

        Supports reification with ``.iff()``.
        """
        if not isinstance(other, IntVar):
            raise TypeError("distance_at_most() expects IntVar")
        _ensure_same_model_pair_fast(self, other)
        if isinstance(max_distance, bool) or not isinstance(max_distance, int):
            raise TypeError("distance_at_most() requires an integer max_distance")
        if max_distance < 0:
            raise ValueError("max_distance must be >= 0")

        return self._relop_intvar(other, "<=", -max_distance) & other._relop_intvar(
            self, "<=", -max_distance
        )

    def _semantic_comparison(self, other, op, offset=0):
        """One symbolic comparison descriptor for both native and affine syntax."""
        semantic = self._model._semantic
        # Derived IntVar implementations (notably products) may allocate
        # on access to their physical slots. Construct the same symbolic
        # descriptor for them; unsupported operands are lowered as opaque
        # constraints at the compilation barrier.
        if semantic.active:
            return None

        lhs = PBExpr.from_item(self)
        if offset:
            lhs = lhs + offset
        return SemanticComparison(PBConstraint(self._model, lhs, op, PBExpr.from_item(other)))

    def _relop_intvar(self, other: "IntVar", op: str, offset: int = 0) -> ClauseGroup:
        _ensure_same_model_pair_fast(self, other)
        m = self._model

        if op in ("<=", "<", ">=", ">"):
            symbolic = self._semantic_comparison(other, op, offset)
            if symbolic is not None:
                return symbolic
            shift = offset + (op == "<") - (op == ">")
            clauses = (
                self._order_implications(other, -shift)
                if op in ("<=", "<")
                else other._order_implications(self, shift)
            )
            return IntRelation(m, clauses, self, other, op, offset)
        if op == "!=":
            if offset != 0:
                raise ValueError("IntVar '!=' with offset is not supported")
            return self != other
        raise ValueError(f"Unsupported IntVar relation {op!r}")

    def _eq_indicator(self, other: "IntVar") -> Literal:
        """Return the one literal shared by every use of ``self == other``."""
        _ensure_same_model_pair_fast(self, other)
        return self._model.canonical_internal_bool(
            ("integer_equality", frozenset((_Identity(self), _Identity(other)))),
            definition=lambda flag: (self == other).iff(flag),
        )

    def __le__(self, value: int | IntVar | _LazyIntExpr | Literal | Term | PBExpr):
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            return self._relop_intvar(value, "<=")
        if isinstance(value, int):
            return self._cmp_lit("<=", value)
        result = _compare_pb_operands(self, "<=", value)
        if result is not NotImplemented:
            return result
        raise TypeError("Int comparisons require an integer or PB-compatible RHS")

    def __lt__(self, value: int | IntVar | _LazyIntExpr | Literal | Term | PBExpr):
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            return self._relop_intvar(value, "<")
        if isinstance(value, int):
            return self._cmp_lit("<", value)
        result = _compare_pb_operands(self, "<", value)
        if result is not NotImplemented:
            return result
        raise TypeError("Int comparisons require an integer or PB-compatible RHS")

    def __ge__(self, value: int | IntVar | _LazyIntExpr | Literal | Term | PBExpr):
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            return self._relop_intvar(value, ">=")
        if isinstance(value, int):
            return self._cmp_lit(">=", value)
        result = _compare_pb_operands(self, ">=", value)
        if result is not NotImplemented:
            return result
        raise TypeError("Int comparisons require an integer or PB-compatible RHS")

    def __gt__(self, value: int | IntVar | _LazyIntExpr | Literal | Term | PBExpr):
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            return self._relop_intvar(value, ">")
        if isinstance(value, int):
            return self._cmp_lit(">", value)
        result = _compare_pb_operands(self, ">", value)
        if result is not NotImplemented:
            return result
        raise TypeError("Int comparisons require an integer or PB-compatible RHS")

    def __eq__(self, value):  # type: ignore[override]
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, int):
            if value < self.lb or value > self.ub:
                return _deferred_constant_constraint(self._model, False)
            if self._offset_source is not None:
                return self._offset_source == value - self._offset_delta
            if (
                self._encoding_pending
                or self._compact_owner is not None
                or self._lazy_predicates is not None
            ):
                literal = self._lazy_predicate("eq", value)
                if literal is not None:
                    return literal
            if self._binary_primary:
                return _binary_integer.equality(self, value)
            if value not in self._eq_lits:
                k = value - self.lb
                ts = self._threshold_lits
                owner = self._encoding_owner()
                # Edge cases can reuse direct threshold/constant literals.
                if owner is not self:
                    lit = owner == value - self.lb + owner.lb
                elif self._span() == 1:
                    lit = self._model._get_bool_constant_literal(True)
                elif k == 0:
                    lit = ~ts[0]
                elif k == self._span() - 1:
                    lit = ts[k - 1]
                else:
                    lit = self._model._predicate_bool(
                        lambda result: result[self] == value, f"{self.name}=={value}"
                    )
                    eq_def = ClauseGroup(
                        self._model,
                        [
                            # lit -> pattern
                            Clause(self._model, [~lit, ts[k - 1]]),
                            Clause(self._model, [~lit, ~ts[k]]),
                            # pattern -> lit
                            Clause(self._model, [~ts[k - 1], ts[k], lit]),
                        ],
                    )
                    self._model._register_literal_definition(lit, eq_def)
                self._eq_lits[value] = lit
                if self._span() > 1 and not self._is_view:
                    self._model._intvar_eq_owner_by_litid[self._model._lit_to_dimacs(lit)] = (
                        self,
                        int(value),
                    )
            return self._eq_lits[value]
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            symbolic = self._semantic_comparison(value, "==")
            if symbolic is not None:
                return symbolic
            left = self._physical_integer() if type(self) is IntVar else self
            right = value._physical_integer() if type(value) is IntVar else value
            if left is not self or right is not value:
                return IntRelation(self._model, left == right, self, value, "==", 0)
            if self._binary_primary or value._binary_primary:
                group = _binary_integer.equal_relation(self, value)
                if group is None:
                    group = self._model._compile_pb_compare(
                        PBExpr.from_item(self), "==", PBExpr.from_item(value)
                    )
                return IntRelation(self._model, group, self, value, "==", 0)
            clauses = self._order_implications(value)
            clauses.extend(value._order_implications(self), inplace=True)
            if () in clauses._enforcement_rows():
                clauses = ClauseGroup._from_dimacs_trusted(self._model, ((),))
            return IntRelation(self._model, clauses, self, value, "==", 0)
        result = _compare_pb_operands(self, "==", value)
        if result is NotImplemented:
            raise _unsupported_comparison_error(self, value)
        return result

    def __ne__(self, value):  # type: ignore[override]
        if isinstance(value, bool):
            raise TypeError("Int comparisons require an integer or PB-compatible RHS")
        if isinstance(value, int):
            if value < self.lb or value > self.ub:
                return _deferred_constant_constraint(self._model, True)
            return ~(self == value)
        if isinstance(value, IntVar):
            _ensure_same_model_pair_fast(self, value)
            symbolic = self._semantic_comparison(value, "!=")
            if symbolic is not None:
                return symbolic
            left = self._physical_integer() if type(self) is IntVar else self
            right = value._physical_integer() if type(value) is IntVar else value
            if left is not self or right is not value:
                return IntRelation(self._model, left != right, self, value, "!=", 0)
            if self._threshold_lits is value._threshold_lits:
                clauses = [] if self.lb != value.lb else [Clause(self._model, [])]
                return IntRelation(self._model, clauses, self, value, "!=", 0)
            if self._binary_primary or value._binary_primary:
                group = _binary_integer.equal_relation(self, value, negate=True)
                if group is None:
                    group = self._model._compile_pb_compare(
                        PBExpr.from_item(self), "!=", PBExpr.from_item(value)
                    )
                return IntRelation(self._model, group, self, value, "!=", 0)
            clauses: list[Clause] = []
            lo = max(self.lb, value.lb)
            hi = min(self.ub, value.ub)
            for v in range(lo, hi + 1):
                # No-new-vars linear encoding: forbid "self == v and other == v"
                # using compact exact-value boundary patterns (clause size <= 4).
                atoms = [*self._exact_value_atoms(v), *value._exact_value_atoms(v)]
                clauses.append(Clause(self._model, [~lit for lit in atoms]))
            return IntRelation(self._model, clauses, self, value, "!=", 0)
        result = _compare_pb_operands(self, "!=", value)
        if result is NotImplemented:
            raise _unsupported_comparison_error(self, value)
        return result


class IntervalVar:
    """Fixed-duration interval variable for scheduling-style constraints.

    The constructor binds two :class:`IntVar` objects, ``start`` and ``end``,
    and enforces ``end == start + duration``. Public horizon is:

    * ``start`` argument = earliest start (inclusive)
    * ``end`` argument = latest end (inclusive)
    """

    __slots__ = ("_model", "name", "start", "end", "duration", "earliest_start", "latest_end")

    __eq__ = __ne__ = _no_identity_comparison
    __hash__ = object.__hash__

    def __init__(self, model: "Model", name: str, *, start: int, duration: int, end: int):
        if (
            isinstance(start, bool)
            or isinstance(duration, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(duration, int)
            or not isinstance(end, int)
        ):
            raise TypeError("Interval bounds and duration must be ints")
        if duration <= 0:
            raise ValueError("Interval duration must be positive")
        if end < start + duration:
            raise ValueError("Interval horizon is too small for the given duration")
        self._model = model
        self.name = name
        self.duration = duration
        self.earliest_start = start
        self.latest_end = end

        # start domain is [start, end - duration] so that start+duration <= end
        start_ub = end - duration
        self.start = model.int(f"{name}.start", lb=start, ub=start_ub)
        self.end = IntVar._from_offset(self.start, duration, f"{name}.end")

    def ends_before(self, other: "IntervalVar") -> ClauseGroup:
        """Return constraint enforcing ``self.end <= other.start``."""
        if not isinstance(other, IntervalVar):
            raise TypeError("ends_before expects IntervalVar")
        _ensure_same_model_pair_fast(self, other)
        return self.end._relop_intvar(other.start, "<=")

    def starts_after(self, other: "IntervalVar") -> ClauseGroup:
        """Return constraint enforcing ``self.start >= other.end``."""
        if not isinstance(other, IntervalVar):
            raise TypeError("starts_after expects IntervalVar")
        _ensure_same_model_pair_fast(self, other)
        return self.start._relop_intvar(other.end, ">=")

    def no_overlap(self, other: "IntervalVar") -> ClauseGroup:
        """Return disjunctive non-overlap: ``self`` before ``other`` OR vice versa."""
        if not isinstance(other, IntervalVar):
            raise TypeError("no_overlap expects IntervalVar")
        _ensure_same_model_pair_fast(self, other)
        if other is self:
            return _deferred_constant_constraint(self._model, False)

        def _build() -> ClauseGroup:
            key = ("interval_no_overlap_sel", _Identity(self), _Identity(other))
            sel = self._model.canonical_internal_bool(key)
            left = self.ends_before(other).only_if(sel)
            right = other.ends_before(self).only_if(~sel)
            return left & right

        def _build_negative() -> ClauseGroup:
            return (self.start < other.end) & (other.start < self.end)

        return SemanticGlobal(self._model, _build, _build_negative)


def _validate_element_index(vector, index):
    _ensure_same_model_pair_fast(vector, index)
    kind = type(vector).__name__
    if index.lb < 0:
        raise ValueError(f"{kind}[IntVar] currently requires index.lb >= 0.")
    if index.ub >= len(vector._items):
        raise ValueError(
            f"{kind} length {len(vector._items)} does not cover index domain [{index.lb}, {index.ub}]."
        )


class _BaseVector:
    """Base class for typed immutable vector containers."""

    __slots__ = ("_model", "name", "_items")
    _item_type: ClassVar[type[object]] = object

    __eq__ = __ne__ = _no_identity_comparison
    __hash__ = object.__hash__

    def __init__(self, model: "Model", name: str, items: Sequence):
        self._model = model
        self.name = name
        self._items = tuple(items)
        expected = type(self)._item_type
        for item in self._items:
            if not isinstance(item, expected):
                raise TypeError(f"{type(self).__name__} expects items of type {expected.__name__}")
            if item._model is not model:
                raise ValueError("Vector items must belong to the same model.")

    def __len__(self):
        return len(self._items)

    def __getitem__(self, i):
        return list(self._items[i]) if isinstance(i, slice) else self._items[i]

    def __iter__(self):
        return iter(self._items)

    def _table_cell_constraint(self, item, value):
        raise NotImplementedError

    def _validate_table_cell(self, item, value) -> None:
        """Validate one table cell without allocating helper literals."""
        return None

    def _normalize_table_row(self, row):
        return tuple(row)

    def is_in(self, rows: Sequence[Sequence]):
        """Return an extensional (allowed-combinations) table constraint.

        This is the fluent convenience form of :meth:`Model.table`; the
        model-level method is the canonical API because it also supports mixed
        typed columns.
        """
        return self._model.table(self._items, allowed=rows)

    def _all_different_pairwise(self) -> ClauseGroup:
        return self._build_all_different(bipartite=False)

    def _build_all_different(self, *, bipartite: bool) -> ClauseGroup:
        model = self._model
        if len(self) < 2:
            return ClauseGroup(model, [])
        if len({id(item) for item in self}) < len(self):
            return ClauseGroup(model, [Clause(model, [])])
        integers = isinstance(self._items[0], IntVar)
        if integers:
            physical = tuple(x._lowering_integer() if type(x) is IntVar else x for x in self)
            if any(a is not b for a, b in zip(self, physical)):
                return IntVector(model, self.name, physical)._build_all_different(
                    bipartite=bipartite
                )
        if integers and any(item._binary_primary for item in self):
            if bipartite and _prefer_binary_bipartite_all_different(self._items):
                for item in self:
                    _binary_integer.materialize_ladder(item)
            else:
                bipartite = False
        if model._inc_state.bound:
            model._reserve_literal_ids_up_to(int(model._inc_state.ip_next_vid))
        if integers and not bipartite:
            rows = _integer_pairwise_rows(model, self._items)
            return ClauseGroup._from_dimacs_trusted(model, rows)
        domains = (
            [range(x.lb, x.ub + 1) for x in self]
            if integers
            else [tuple(x.choices) + ((None,) if x.nullable else ()) for x in self]
        )
        analysis = _filter_all_different_domains(domains)
        if analysis is None:
            return ClauseGroup(model, [Clause(model, [])])
        supported = analysis
        clauses, amo_groups = ClauseStorage(), []

        def atoms(item, value):
            if integers:
                return item._exact_value_atoms(value)
            return [item._none_indicator() if value is None else item._choice_lits[value]]

        columns: dict[object, list[IntVar | EnumVar]] = {}
        for item, domain, kept in zip(self, domains, supported):
            if kept is not domain:
                if integers:
                    start = item.lb
                    for lo, hi in _integer_runs(kept) + [(item.ub + 1, item.ub + 1)]:
                        if start < lo:
                            boundary = [item < start] if start > item.lb else []
                            if lo <= item.ub:
                                boundary.append(item >= lo)
                            clauses.append(Clause(model, boundary).dimacs)
                        start = hi + 1
                else:
                    allowed = set(kept)
                    clauses.extend(
                        (model._lit_to_dimacs(~atom),)
                        for value in domain
                        if value not in allowed
                        for atom in atoms(item, value)
                    )
            if bipartite:
                for value in kept:
                    columns.setdefault(value, []).append(item)

        if not bipartite:
            for i, left in enumerate(self._items):
                for right in self._items[i + 1 :]:
                    clauses.extend((left != right)._enforcement_rows())

        for value, owners in columns.items():
            if len(owners) > 1:
                if integers and len(owners) == 2:
                    patterns = [atoms(item, value) for item in owners]
                    clauses.append(
                        tuple(
                            model._lit_to_dimacs(~atom) for pattern in patterns for atom in pattern
                        )
                    )
                else:
                    col = [
                        model._lit_to_dimacs(
                            cast(EnumVar, item)._none_indicator()
                            if value is None
                            else cast(Literal, item == value)
                        )
                        for item in owners
                    ]
                    cnf = _encode_amo(col, model._top_id())
                    clauses.extend(model._cnfplus_to_clausegroup(cnf)._enforcement_rows())
                    amo_groups.append(col)
        return ClauseGroup._from_dimacs_trusted(model, clauses, amo_groups=amo_groups)

    def _not_all_different(self) -> ClauseGroup:
        clauses: list[tuple[int, ...]] = []
        witnesses: list[Literal] = []
        for i, left in enumerate(self._items):
            for right in self._items[i + 1 :]:
                if left is right:
                    return ClauseGroup(self._model, [])
                if isinstance(left, IntVar) and (left.ub < right.lb or right.ub < left.lb):
                    continue
                witness = self._model.bool()
                # A witness need only establish equality, not detect it in both directions.
                clauses.extend((left == right).only_if(witness)._enforcement_rows())
                witnesses.append(witness)
        clauses.append(tuple(self._model._lit_to_dimacs(w) for w in witnesses))
        return ClauseGroup._from_dimacs_trusted(self._model, clauses)

    def _not_all_different_columns(self, columns) -> ClauseGroup:
        # The encoder dispatcher depends on the variable types in this module.
        from .compilation.encoders import _EncoderDispatch

        if len(self) < 32:
            return self._not_all_different()
        clauses, collisions = [], []
        for column in columns:
            if len(column) < 2:
                continue
            definitions, outputs = _EncoderDispatch._build_sequential_ge_counter(
                self._model, column, thresholds=[2]
            )
            clauses.extend(definitions)
            collision = outputs[2]
            if collision is True:
                return ClauseGroup(self._model, [])
            if collision is not False:
                collisions.append(collision)
        clauses.append(Clause(self._model, collisions))
        return ClauseGroup(self._model, clauses)


class _BaseDict:
    """Base class for typed immutable keyed containers."""

    __slots__ = ("_model", "name", "_map")
    _item_type: ClassVar[type[object]] = object

    __eq__ = __ne__ = _no_identity_comparison
    __hash__ = object.__hash__

    def __init__(self, model: "Model", name: str, mapping: dict):
        self._model = model
        self.name = name
        self._map = dict(mapping)
        expected = type(self)._item_type
        for item in self._map.values():
            if not isinstance(item, expected):
                raise TypeError(f"{type(self).__name__} expects values of type {expected.__name__}")
            if item._model is not model:
                raise ValueError("Dictionary values must belong to the same model.")

    def __getitem__(self, key):
        return self._map[key]

    def __iter__(self):
        return iter(self._map)

    def items(self):
        """Return ``(key, value)`` pairs."""
        return self._map.items()

    def keys(self):
        """Return dictionary keys."""
        return self._map.keys()

    def values(self):
        """Return dictionary values."""
        return self._map.values()

    def __len__(self):
        return len(self._map)


class BoolVector(_BaseVector):
    """Vector of Boolean literals."""

    _item_type = Literal

    def __getitem__(self, index):
        if isinstance(index, IntVar):
            _validate_element_index(self, index)
            return _VectorElementBool(self._model, self._items, index)
        return super().__getitem__(index)

    def at_most_one(self):
        """Return a cardinality constraint enforcing at most one true literal."""
        if not self._items:
            return _deferred_constant_constraint(self._model, True)
        return sum_expr(self._items) <= 1

    def exactly_one(self):
        """Return a cardinality constraint enforcing exactly one true literal."""
        if not self._items:
            return _deferred_constant_constraint(self._model, False)
        return sum_expr(self._items) == 1

    def at_least_one(self):
        """Return a single clause enforcing at least one true literal."""
        if not self._items:
            return Clause(self._model, [])
        return Clause.from_iterable(self._items)

    def _table_cell_constraint(self, item, value):
        if not isinstance(value, bool):
            raise TypeError("BoolVector.is_in() rows must contain booleans.")
        return item if value else ~item

    def _validate_table_cell(self, item, value) -> None:
        if not isinstance(value, bool):
            raise TypeError("BoolVector.is_in() rows must contain booleans.")

    def __mul__(self, other):
        """Return a weighted PB expression from vector literals.

        Supported forms:
            ``bool_vector * [w1, w2, ...]``
            ``bool_vector * (w1, w2, ...)``
        """
        if not isinstance(other, (list, tuple)):
            raise TypeError("BoolVector multiplication expects a list/tuple of integer weights.")
        if len(other) != len(self._items):
            raise ValueError("Weights length must match BoolVector length.")
        terms: list[Term] = []
        for lit, w in zip(self._items, other):
            if isinstance(w, bool) or not isinstance(w, int):
                raise TypeError("All BoolVector weights must be integers (bool is not allowed).")
            if w == 0:
                continue
            terms.append(Term(int(w), lit))
        return PBExpr(self._model, terms, 0)

    def __rmul__(self, other):
        return self.__mul__(other)


class EnumVector(_BaseVector):
    """Vector of :class:`EnumVar` values."""

    _item_type = EnumVar

    def _table_cell_constraint(self, item, value):
        if value is None:
            if not item.nullable:
                raise ValueError("EnumVector.is_in() row uses None for non-nullable enum.")
            return ClauseGroup(
                item._model, [Clause(item._model, [~lit]) for lit in item._choice_lits.values()]
            )
        item._choice_literal(value)
        return item == value

    def _validate_table_cell(self, item, value) -> None:
        if value is None:
            if not item.nullable:
                raise ValueError("EnumVector.is_in() row uses None for non-nullable enum.")
            return
        item._choice_literal(value)

    def _all_different_columns(self):
        if not self._items:
            return
        for label in self._items[0].choices:
            yield [item._choice_lits[label] for item in self._items]
        nullable = [item for item in self._items if item.nullable]
        if len(nullable) > 1:
            yield [item._none_indicator() for item in nullable]

    def _all_different_bipartite(self) -> ClauseGroup:
        return self._build_all_different(bipartite=True)

    def _not_all_different_bipartite(self) -> ClauseGroup:
        return self._not_all_different_columns(self._all_different_columns())

    def all_different(self, backend: str = "auto") -> ClauseGroup:
        """Return an all-different constraint supporting ``.iff()`` and ``.implies()``.

        Backends:
            ``auto`` (default): column-wise AMO; small nullable vectors use pairwise comparisons.
            ``bipartite``: column-wise AMO, including the nullable ``None`` value.
            ``pairwise``: pairwise enum inequality constraints.
        """
        if backend == "auto":
            backend = (
                "pairwise"
                if len(self) < 32 and any(item.nullable for item in self._items)
                else "bipartite"
            )
        if backend == "pairwise":
            builder = self._all_different_pairwise
        elif backend == "bipartite":
            builder = self._all_different_bipartite
        elif backend == "sorting":
            raise ValueError("sorting backend is not supported for EnumVector.all_different().")
        else:
            raise ValueError("Unknown all_different backend.")
        if self._items and any(ev.choices != self._items[0].choices for ev in self._items[1:]):
            raise ValueError("EnumVector.all_different() requires matching enum choices.")
        opposite = (
            self._not_all_different_bipartite if backend == "bipartite" else self._not_all_different
        )
        return _ReifiableClauseGroup(self._model, builder, opposite)


class IntSetVector(_BaseVector):
    """Vector of :class:`IntSetVar` values."""

    _item_type = IntSetVar

    @staticmethod
    def _normalize_set_value(value) -> frozenset[int]:
        return frozenset(IntSetVar._coerce_constant_values(value))

    def _normalize_table_row(self, row):
        return tuple(self._normalize_set_value(v) for v in row)

    def _validate_table_cell(self, item, value) -> None:
        self._normalize_set_value(value)

    def _table_cell_constraint(self, item, value):
        return item == self._normalize_set_value(value)

    def is_in(self, rows: Sequence[Sequence]):
        """Return an allowed-combinations table over integer-set values."""
        norm_rows: list[tuple] = []
        seen = set()
        for raw_row in rows:
            row = tuple(raw_row)
            if len(row) != len(self._items):
                raise ValueError("Table rows must match vector length.")
            normalized = self._normalize_table_row(row)
            if any(
                value not in item._member_lits
                for item, values in zip(self._items, normalized)
                for value in values
            ):
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            norm_rows.append(normalized)
        if not norm_rows:
            return _deferred_constant_constraint(self._model, False)

        def _row_atoms(row):
            for item, values in zip(self._items, row):
                for value, literal in item._member_lits.items():
                    yield literal if value in values else ~literal

        def _build() -> ClauseGroup:
            selectors = [self._model.bool() for _ in norm_rows]
            clauses = [Clause(self._model, selectors)]
            for selector, row in zip(selectors, norm_rows):
                clauses.extend(Clause(self._model, [~selector, atom]) for atom in _row_atoms(row))
            return ClauseGroup(self._model, clauses)

        def _build_negative() -> ClauseGroup:
            return ClauseGroup(
                self._model,
                [Clause(self._model, [~atom for atom in _row_atoms(row)]) for row in norm_rows],
            )

        return _ReifiableClauseGroup(self._model, _build, _build_negative)


@cached_operation(normalize={"items": tuple})
def _running_aggregate(model, items, kind, name=None):
    if not items:
        raise ValueError(f"Cannot compute running_{kind} of an empty IntVector.")
    out_name = model._reserve_name(name)
    model._assert_names_available(out_name, *(f"{out_name}[{i}]" for i in range(1, len(items))))
    model._reserve_container_name(out_name)
    out = [items[0]]
    for i, item in enumerate(items[1:], start=1):
        step_name = f"{out_name}[{i}]"
        previous = out[-1]
        if kind == "sum":
            step = model.int(step_name, previous.lb + item.lb, previous.ub + item.ub)
            model &= step == previous + item
        elif kind == "max":
            step = model.max([previous, item], name=step_name)
        else:
            step = model.min([previous, item], name=step_name)
        out.append(step)
    return IntVector(model, out_name, out)


class IntVector(_BaseVector):
    """Vector of :class:`IntVar` values with common global helpers."""

    _item_type = IntVar

    def _table_cell_constraint(self, item, value):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("IntVector.is_in() rows must contain integers.")
        return item == value

    def _validate_table_cell(self, item, value) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("IntVector.is_in() rows must contain integers.")

    def __getitem__(self, i):
        """Return item/slice, or a variable-index element view.

        For ``vec[idx]`` with ``idx`` as :class:`IntVar`, the index domain must
        satisfy:
            * ``idx.lb >= 0``
            * ``idx.ub < len(vec)``
        """
        if isinstance(i, IntVar):
            _validate_element_index(self, i)
            return _VectorElementInt(self._model, self._items, i)
        return super().__getitem__(i)

    def max(self, name: Optional[str] = None):
        """Create and return an ``IntVar`` equal to the maximum of the vector.

        This is encoded directly on ladder threshold bits (bitwise OR across
        ``x >= k`` predicates), avoiding PB/cardinality encoders.
        """
        if not self._items:
            raise ValueError("Cannot compute max of an empty IntVector.")
        if len(self._items) == 1:
            return self._items[0]
        return self._model._lazy_extreme(self._items, "max", name=name)

    def min(self, name: Optional[str] = None):
        """Create and return an ``IntVar`` equal to the minimum of the vector.

        This is encoded directly on ladder threshold bits (bitwise AND across
        ``x >= k`` predicates), avoiding PB/cardinality encoders.
        """
        if not self._items:
            raise ValueError("Cannot compute min of an empty IntVector.")
        if len(self._items) == 1:
            return self._items[0]
        return self._model._lazy_extreme(self._items, "min", name=name)

    def upper_bound(self, name: Optional[str] = None):
        """Create an ``IntVar`` constrained to be >= every element in the vector.

        It is cheaper than :meth:`max` because it emits only the clauses needed
        for the upper bound.
        """
        if not self._items:
            raise ValueError("Cannot compute upper_bound of an empty IntVector.")
        return MaxExpr(self._model, self._items, "upper_bound", name=name)

    def lower_bound(self, name: Optional[str] = None):
        """Create an ``IntVar`` constrained to be <= every element in the vector.

        It is cheaper than :meth:`min` because it emits only the clauses needed
        for the lower bound.
        """
        if not self._items:
            raise ValueError("Cannot compute lower_bound of an empty IntVector.")
        return MaxExpr(self._model, self._items, "lower_bound", name=name)

    def running_max(self, name: Optional[str] = None) -> "IntVector":
        """Return prefix maxima as an ``IntVector``.

        ``out[i]`` equals ``max(self[:i+1])``. Values are built cumulatively.
        """
        return _running_aggregate(self._model, self._items, "max", name=name)

    def running_min(self, name: Optional[str] = None) -> "IntVector":
        """Return prefix minima as an ``IntVector``.

        ``out[i]`` equals ``min(self[:i+1])`` and is built cumulatively.
        """
        return _running_aggregate(self._model, self._items, "min", name=name)

    def running_sum(self, name: Optional[str] = None) -> "IntVector":
        """Return prefix sums as an ``IntVector``.

        ``out[i]`` equals ``sum(self[:i+1])``. Each step uses one fresh integer
        variable.
        """
        return _running_aggregate(self._model, self._items, "sum", name=name)

    def _all_different_bipartite(self) -> ClauseGroup:
        return self._build_all_different(bipartite=True)

    def _not_all_different_bipartite(self) -> ClauseGroup:
        vector = self._physical_distinct_vector()
        items = vector._items
        # Value columns cost about 7*n*d clauses, pairs about n*n*d.
        if (
            len(items) < 10
            or len({id(x) for x in items}) < len(items)
            or any(x._binary_primary for x in items)
            and not (
                _prefer_binary_bipartite_all_different(items)
                and all(_binary_integer.ladder_ready(x) for x in items)
            )
        ):
            return vector._not_all_different()
        return vector._not_all_different_shared_value()

    def _not_all_different_shared_value(self) -> ClauseGroup:
        """Order-encode one shared value taken by at least two items.

        Exact collision counts reject values without two candidates. Selected
        items equal the shared value, so a last candidate pair is also pruned.
        """
        # The encoder dispatcher depends on the variable types in this module.
        from .compilation.encoders import _EncoderDispatch as dispatch

        model = self._model
        owners = {}
        for x in self:
            for value in range(x.lb, x.ub + 1):
                owners.setdefault(value, []).append(x)
        values = sorted(owners)
        position = {value: i for i, value in enumerate(values)}
        # cuts[i] means that the shared value is at least values[i].
        cuts = [True, *(model.bool() for _ in values[1:]), False]
        clauses = []

        def at_least_two(literals):
            definitions, outputs = dispatch._build_sequential_ge_counter(
                model, literals, thresholds=[2]
            )
            clauses.extend(definitions)
            return outputs[2]

        for i, value in enumerate(values):
            column = owners[value]
            collision = len(column) > 1 and at_least_two([x == value for x in column])
            above = dispatch._negate_bool_or_lit(cuts[i + 1])
            dispatch._lit_implies(clauses, model, cuts[i + 1], cuts[i])
            dispatch._lit_conj_implies(clauses, model, cuts[i], above, collision)

        selectors = [model.bool() for _ in self]
        for x, selected in zip(self, selectors):
            first = position[x.lb]
            for i in range(first, position[x.ub] + 2):
                rank = dispatch._int_cmp_constraint(x, ">=", x.lb + i - first)
                dispatch._lit_conj_implies(clauses, model, selected, rank, cuts[i])
                dispatch._lit_conj_implies(clauses, model, selected, cuts[i], rank)
        dispatch._lit_implies(clauses, model, True, at_least_two(selectors))
        return ClauseGroup(model, clauses)

    def all_different(self, backend: str = "auto") -> ClauseGroup:
        """Return an all-different constraint supporting ``.iff()`` and ``.implies()``.

        Backends:
            ``auto`` (default): chooses between pairwise and bipartite encodings.
            ``pairwise``: pairwise integer inequality constraints.
            ``bipartite``: channel to exact-value indicators + column AMOs.
        """
        if backend == "auto":
            builder, opposite = self._all_different_auto, self._not_all_different_auto
        elif backend == "pairwise":
            builder, opposite = self._all_different_pairwise, self._not_all_different_pairwise
        elif backend == "bipartite":
            builder, opposite = self._all_different_bipartite, self._not_all_different_bipartite
        else:
            raise ValueError("Unknown all_different backend.")

        items = tuple(self._items)
        return SemanticGlobal(
            self._model,
            builder,
            opposite,
            facts=GlobalFacts(relations=((items, None),), exact=True),
            valid=lambda: len(items) == len(self._items)
            and all(a is b for a, b in zip(items, self._items)),
        )

    def _physical_distinct_vector(self):
        items = tuple(x._lowering_integer() if type(x) is IntVar else x for x in self)
        return IntVector(self._model, self.name, items)

    def _prefers_bipartite(self):
        prefer = (
            _prefer_binary_bipartite_all_different
            if any(x._binary_primary for x in self)
            else _prefer_bipartite_all_different
        )
        return prefer(self._items)

    def _all_different_auto(self):
        vector = self._physical_distinct_vector()
        return (
            vector._all_different_bipartite()
            if vector._prefers_bipartite()
            else vector._all_different_pairwise()
        )

    def _not_all_different_auto(self):
        # Follow the positive side, whose value predicates can be shared.
        vector = self._physical_distinct_vector()
        return (
            vector._not_all_different_bipartite()
            if vector._prefers_bipartite()
            else vector._not_all_different()
        )

    def _not_all_different_pairwise(self):
        return self._physical_distinct_vector()._not_all_different()

    def increasing(self) -> ClauseGroup:
        """Return nondecreasing chain constraints ``x[i] <= x[i+1]``."""
        return self._increasing(False)

    def _increasing(self, strict):
        # Ordering encoders depend on the completed integer variable types.
        from .globals.ordering import increasing_rows

        model = self._model
        items = tuple(self._items)
        comparisons = tuple(
            PBConstraint(
                model, PBExpr.from_item(left), "<" if strict else "<=", PBExpr.from_item(right)
            )
            for left, right in zip(items, items[1:])
        )

        def positive():
            return increasing_rows(model, items, strict)

        def negative():
            clauses, witnesses = [], []
            for left, right in zip(items, items[1:]):
                witness = model.bool()
                witnesses.append(witness)
                clauses.extend(
                    (left >= right if strict else left > right).only_if(witness)._enforcement_rows()
                )
            clauses.append(Clause(model, witnesses))
            return ClauseGroup(model, clauses)

        return SemanticGlobal(
            model,
            positive,
            negative,
            facts=GlobalFacts(
                rows=comparisons,
                relations=((items, None),) if strict and len(items) >= 2 else (),
                exact=True,
            ),
        )

    def lexicographic_less_or_equal(self, other: "IntVector") -> ClauseGroup:
        """Return non-strict lexicographic ordering."""
        return self._lexicographic(other, strict=False)

    def lexicographic_less_than(self, other: "IntVector") -> ClauseGroup:
        """Return strict lexicographic ordering."""
        return self._lexicographic(other, strict=True)

    def _lexicographic(self, other, *, strict):
        if not isinstance(other, IntVector):
            name = "lexicographic_less_than" if strict else "lexicographic_less_or_equal"
            raise TypeError(f"{name} expects IntVector")
        _ensure_same_model_pair_fast(self, other)
        left, right = tuple(self._items), tuple(other._items)
        if len(left) != len(right):
            raise ValueError("Vector lengths differ")
        if not left:
            return _deferred_constant_constraint(self._model, not strict)

        def indicator():
            # Ordering encoders depend on the completed integer variable types.
            from .globals.ordering import lex_indicator

            if strict:
                return lex_indicator(self._model, left, right)
            return ~lex_indicator(self._model, right, left)

        def build(negative=False):
            flag = indicator()
            return ClauseGroup(self._model, [Clause(self._model, [~flag if negative else flag])])

        expr = PBExpr.from_item(left[0])
        row = expr < right[0] if strict and len(left) == 1 else expr <= right[0]
        return SemanticGlobal(
            self._model, build, lambda: build(True), facts=GlobalFacts(rows=(row,))
        )

    def __eq__(self, other):  # type: ignore[override]
        raise TypeError("Vector equality is ambiguous; use explicit methods.")

    def __le__(self, other):
        raise TypeError("Vector ordering is ambiguous; use lexicographic_less_than().")

    def __ne__(self, other):  # type: ignore[override]
        if not isinstance(other, IntVector):
            raise _unsupported_comparison_error(self, other)
        _ensure_same_model_pair_fast(self, other)
        if len(self) != len(other):
            raise ValueError("Vector lengths differ")
        if not self:
            return _deferred_constant_constraint(self._model, False)

        def _build() -> ClauseGroup:
            diff_clause = Clause.from_iterable(
                [self[i]._neq_indicator(other[i]) for i in range(len(self))]
            )
            return ClauseGroup(self._model, [diff_clause])

        return DeferredClauseGroup(self._model, _build, semantic_deferred=True)


class BoolDict(_BaseDict):
    """Keyed mapping from user keys to Boolean literals."""

    _item_type = Literal


class EnumDict(_BaseDict):
    """Keyed mapping from user keys to :class:`EnumVar` values."""

    _item_type = EnumVar


class IntDict(_BaseDict):
    """Keyed mapping from user keys to :class:`IntVar` values."""

    _item_type = IntVar


class IntSetDict(_BaseDict):
    """Keyed mapping from user keys to :class:`IntSetVar` values."""

    _item_type = IntSetVar


class _BaseMatrixView:
    """Typed matrix view supporting NumPy-like slicing and flattening."""

    __slots__ = ("_model", "name", "_grid", "_rows", "_cols")
    _vector_type = _BaseVector
    _matrix_view_type: ClassVar[type[_BaseMatrixView] | None] = None

    __eq__ = __ne__ = _no_identity_comparison
    __hash__ = object.__hash__

    def __init__(self, model: "Model", name: str, grid: Sequence[Sequence]):
        self._model = model
        self.name = name
        # Keep a view over the provided grid. This avoids a full matrix copy on
        # every indexing call from matrix containers.
        self._grid = grid
        self._rows = len(self._grid)
        self._cols = len(self._grid[0]) if self._rows else 0

    def row(self, r: int):
        """Return row ``r`` as a typed vector view."""
        return self._vector_type(self._model, f"{self.name}.row({r})", self._grid[r])

    def col(self, c: int):
        """Return column ``c`` as a typed vector view."""
        return self._vector_type(
            self._model, f"{self.name}.col({c})", [self._grid[r][c] for r in range(self._rows)]
        )

    def flatten(self):
        """Return all cells in row-major order as a typed vector view."""
        return self._vector_type(
            self._model,
            f"{self.name}.flatten()",
            [x for row in self._grid for x in row],
        )

    def _slice_range(self, s: slice, n: int) -> range:
        return range(*s.indices(n))

    def __getitem__(self, key):
        if isinstance(key, int):
            # Allow chained indexing: matrix[i][j].
            return self.row(key)
        if isinstance(key, tuple) and len(key) == 2:
            rk, ck = key
            if isinstance(rk, int) and isinstance(ck, int):
                return self._grid[rk][ck]
            if isinstance(rk, int) and isinstance(ck, IntVar) and self._vector_type is IntVector:
                return self.row(rk)[ck]
            if isinstance(rk, int) and isinstance(ck, slice):
                cols = self._slice_range(ck, self._cols)
                return self._vector_type(
                    self._model, f"{self.name}[{rk},:]", [self._grid[rk][c] for c in cols]
                )
            if isinstance(rk, slice) and isinstance(ck, int):
                rows = self._slice_range(rk, self._rows)
                return self._vector_type(
                    self._model, f"{self.name}[:,{ck}]", [self._grid[r][ck] for r in rows]
                )
            if isinstance(rk, slice) and isinstance(ck, slice):
                rows = self._slice_range(rk, self._rows)
                cols = self._slice_range(ck, self._cols)
                sub = [[self._grid[r][c] for c in cols] for r in rows]
                return self._matrix_view_type(self._model, f"{self.name}[{rk},{ck}]", sub)
            raise TypeError("Matrix indices must be ints or slices.")
        raise TypeError("Use matrix[row, col] or matrix[row][col] indexing for matrix access.")


class IntMatrixView(_BaseMatrixView):
    _vector_type = IntVector


class BoolMatrixView(_BaseMatrixView):
    _vector_type = BoolVector


class EnumMatrixView(_BaseMatrixView):
    _vector_type = EnumVector


class IntMatrix(_BaseMatrixView):
    """Dense matrix of :class:`IntVar` cells."""

    __slots__ = ()
    _vector_type = IntVector
    _matrix_view_type = IntMatrixView

    def __init__(self, model: "Model", name: str, rows: int, cols: int, lb: int, ub: int):
        self._model = model
        self.name = name
        self._rows = rows
        self._cols = cols
        self._grid = [
            [model.int(f"{name}[{r},{c}]", lb=lb, ub=ub) for c in range(cols)] for r in range(rows)
        ]


class BoolMatrix(_BaseMatrixView):
    """Dense matrix of Boolean literals."""

    __slots__ = ()
    _vector_type = BoolVector
    _matrix_view_type = BoolMatrixView

    def __init__(self, model: "Model", name: str, rows: int, cols: int):
        self._model = model
        self.name = name
        self._rows = rows
        self._cols = cols
        self._grid = [[model.bool(f"{name}[{r},{c}]") for c in range(cols)] for r in range(rows)]


class EnumMatrix(_BaseMatrixView):
    """Dense matrix of :class:`EnumVar` cells."""

    __slots__ = ()
    _vector_type = EnumVector
    _matrix_view_type = EnumMatrixView

    def __init__(
        self,
        model: "Model",
        name: str,
        rows: int,
        cols: int,
        choices: Sequence[str | int],
        nullable: bool = False,
    ):
        self._model = model
        self.name = name
        self._rows = rows
        self._cols = cols
        self._grid = [
            [
                model.enum(f"{name}[{r},{c}]", choices=choices, nullable=nullable)
                for c in range(cols)
            ]
            for r in range(rows)
        ]


class AssignmentView:
    """Decoded view over a raw SAT/MaxSAT model for a specific :class:`Model`."""

    __slots__ = ("_model", "_raw_model", "_true_vars", "_top_id", "_integer_declarations")

    def __init__(self, model: "Model", raw_model: Sequence[int]):
        self._model = model
        self._top_id = model._top_id()
        self._integer_declarations = model._variable_state.integer_declarations
        raw_model = list(raw_model)
        if set(map(type, raw_model)) <= {int}:
            truth = dict(zip(map(abs, raw_model), map((0).__lt__, raw_model)))
            if len(truth) == len(raw_model) and 0 not in truth:
                self._raw_model = raw_model
                self._true_vars = truth
                return
        normalized: list[int] = []
        truth = {}
        for raw_lit in raw_model:
            if isinstance(raw_lit, bool) or not isinstance(raw_lit, int):
                raise TypeError("Raw model literals must be integers.")
            lit = int(raw_lit)
            if lit == 0:
                raise ValueError("Raw model contains literal 0.")
            var_id = abs(lit)
            if var_id in truth:
                raise ValueError("Raw model contains duplicate or contradictory literals.")
            truth[var_id] = lit > 0
            normalized.append(lit)
        self._raw_model = normalized
        self._true_vars = truth

    @property
    def raw(self) -> list[int]:
        """Return a copy of the raw solver model literals."""
        return list(self._raw_model)

    def val(self, obj: Any) -> Any:
        """Decode a variable, expression, or nested container from this assignment."""
        owner = getattr(obj, "_model", None)
        if owner is not None and owner is not self._model:
            raise ValueError("Decoded objects must belong to the same model.")
        if isinstance(obj, Literal):
            return self._decode_literal(obj)
        if isinstance(obj, IntVar):
            return obj._decode(self)
        if isinstance(
            obj,
            (Term, PBExpr, _LazyIntExpr, _MultiplexerInt, _VectorElementBool, _VectorElementInt),
        ):
            return self._evaluate_expression(obj)
        if isinstance(obj, EnumVar):
            return next(
                (choice for choice in obj.choices if self.val(obj._choice_lits[choice])), None
            )
        if isinstance(obj, IntSetVar):
            return {v for v in obj.universe if self.val(obj._member_lits[v])}
        if isinstance(obj, _BaseVector):
            return [self.val(x) for x in obj]
        if isinstance(obj, (_BaseMatrixView, IntMatrix, BoolMatrix, EnumMatrix)):
            return [[self.val(x) for x in row] for row in obj._grid]
        if isinstance(obj, (_BaseDict, dict)):
            return {key: self.val(value) for key, value in obj.items()}
        if isinstance(obj, list):
            return [self.val(x) for x in obj]
        if isinstance(obj, tuple):
            return tuple(self.val(x) for x in obj)
        if isinstance(obj, IntervalVar):
            return {
                "start": self.val(obj.start),
                "end": self.val(obj.end),
                "duration": obj.duration,
            }
        raise TypeError(f"Unsupported decode target: {type(obj)!r}")

    def _check_snapshot(self, var_id: int) -> None:
        if var_id > self._top_id:
            raise ValueError("Cannot decode a variable created after this saved assignment.")

    def _decode_literal(self, literal: Literal) -> bool:
        truth = self._true_vars.get(literal.id)
        if truth is None or literal.id > self._top_id:
            if isinstance(literal, _PredicateLiteral):
                truth = bool(literal._evaluate(self))
            else:
                for value, constant in self._model._const_lits.items():
                    if constant.id == literal.id:
                        truth = value
                        break
                else:
                    self._check_snapshot(literal.id)
                    truth = False
        return truth if literal.polarity else not truth

    def _decode_integer(self, integer: IntVar) -> int:
        # A newly declared integer may be compressed to a singleton with
        # no physical bits. Checking only DIMACS IDs cannot detect it.
        if integer._declaration_id > self._integer_declarations:
            raise ValueError("Cannot decode a variable created after this saved assignment.")
        if integer._offset_source is not None:
            return self.val(integer._offset_source) + integer._offset_delta
        # Public equality indicators can predate the physical representation.
        # Honor explicit raw-assignment hints without realizing any definition.
        # Never evaluate a missing predicate here: its evaluator decodes this
        # same integer and would recurse.
        if integer._lazy_predicates:
            for (kind, value), literal in integer._lazy_predicates.items():
                if kind != "eq" or literal.id > self._top_id:
                    continue
                truth = self._true_vars.get(literal.id)
                if truth is not None and truth == literal.polarity:
                    return value
        if integer._compact_owner is not None:
            return self._decode_integer(integer._compact_owner)
        if integer._encoding_pending:
            raise ValueError("Integer encoding is pending; compile the model before decoding.")
        if integer._binary_primary:
            binary_bits = integer._binary_view
            assert binary_bits is not None
            for bit in binary_bits:
                self._check_snapshot(bit)
            for value, literal in integer._eq_lits.items():
                if literal.id <= self._top_id and self._true_vars.get(literal.id, False):
                    return value
            decoded = integer.lb + sum(
                (1 << i for i, bit in enumerate(binary_bits) if self._true_vars.get(bit, False)), 0
            )
            return min(decoded, integer.ub)
        bits = integer._threshold_lits
        if isinstance(bits, ThresholdLiterals):
            self._check_snapshot(bits.start)
        for value, literal in integer._eq_lits.items():
            # Later helpers may reuse IDs belonging to old solver auxiliaries.
            if literal.id <= self._top_id and literal.id in self._true_vars and self.val(literal):
                return value
        count = self._count_thresholds(bits)
        return min(integer.lb + count, integer.ub)

    def _count_thresholds(self, bits: Sequence[Literal]) -> int:
        if not isinstance(bits, ThresholdLiterals):
            return sum(1 for literal in bits if self.val(literal))
        end = bits.start + len(bits)
        if len(bits) <= len(self._true_vars):
            count = sum(bool(self._true_vars.get(var_id)) for var_id in range(bits.start, end))
        else:
            count = sum(
                1
                for var_id, truth in self._true_vars.items()
                if truth and bits.start <= var_id < end
            )
        # Preserve the behavior of exposed literal objects if they were modified.
        for index, literal in bits._cache.items():
            original_id = bits.start + index
            if literal.id != original_id or not literal.polarity:
                count -= bool(self._true_vars.get(original_id))
                truth = bool(self._true_vars.get(literal.id))
                count += truth if literal.polarity else not truth
        return count

    def _evaluate_expression(self, expression):
        if isinstance(expression, Term):
            return expression.coefficient * self.val(expression.literal)
        if isinstance(expression, PBExpr):
            return (
                expression.constant
                + sum(term.coefficient * self.val(term.literal) for term in expression.terms)
                + sum(coefficient * self.val(value) for coefficient, value in expression.int_terms)
            )
        if isinstance(expression, AbsExpr):
            return abs(self.val(expression._src))
        if isinstance(expression, PowerExpr):
            return self.val(expression._src) ** expression._exponent
        if isinstance(expression, NValueExpr):
            return len(
                {self.val(item) for item in expression._items}.difference(expression._excluded)
            )
        if isinstance(expression, DivExpr):
            return self.val(expression._src) // expression._divisor
        if isinstance(expression, ModExpr):
            return self.val(expression._src) % expression._divisor
        if isinstance(expression, ScaleExpr):
            return self.val(expression._src) * expression._factor
        if isinstance(expression, MaxExpr):
            realized = expression._realized
            if expression._kind in {"upper_bound", "lower_bound"} and realized is not None:
                if realized.lb == realized.ub or realized._value_literals()[0].id <= self._top_id:
                    return self.val(realized)
            values = [self.val(x) for x in expression._items]
            return max(values) if expression._kind in {"max", "upper_bound"} else min(values)
        if isinstance(expression, _MultiplexerInt):
            index = self.val(expression._index_var) - expression._index_var.lb
            return expression._array[index]
        if isinstance(expression, _VectorElementBool):
            value = self.val(expression._items[self.val(expression._index_var)])
            return value if expression._expected else not value
        if isinstance(expression, _VectorElementInt):
            return self.val(expression._items[self.val(expression._index_var)])
        raise TypeError(f"Unsupported decode target: {type(expression)!r}")

    def __getitem__(self, obj: Any) -> Any:
        """Alias for :meth:`val` allowing indexed access ``result[my_var]``."""
        return self.val(obj)


IntMatrixView._matrix_view_type = IntMatrixView

BoolMatrixView._matrix_view_type = BoolMatrixView

EnumMatrixView._matrix_view_type = EnumMatrixView

from __future__ import annotations
import math
import sys
import time
from dataclasses import dataclass
from functools import reduce, partial
from typing import Iterable, Mapping, Optional, Sequence
from hermax.encoder._packed import _ModelPBCompiler
from .compiled_constraint import CompiledConstraint
from hermax.encoder import _weighted_sum
from hermax.encoder._cardinality_policy import reified_equality_lower_bound
from ..integer.sum import compile_sum, compile_binary_sum, addition_encoding
from hermax.internal import _encoding_policy as policy
from hermax.internal._clause_storage import ClauseStorage
from .counting import (
    count_thresholds,
    count_clause_upper,
    merge_thresholds,
    _append_implication,
    reified_count_clause_upper,
)
from ..integer.weighted_sum import compile_weighted_sum
from ..integer.affine import (
    IntegerSum,
    extract_integer_sum,
    extract_affine_parts,
    semantic_affine_pair,
    analyze_affine_side,
    AffineSide,
)
from .domain_frontier import affine_leq_cuts
from ..integer.binary import uses_binary_integer, compile_lowered_pb as compile_binary_integer_pb
from hermax.internal.pb_normalize import (
    normalize_signed_terms,
    reduce_positive_bound,
    ReducedPBBound,
)

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..core import Model

from ..expressions import (
    Clause,
    ClauseGroup,
    Literal,
    PBExpr,
    _detection_error,
    _nonlinear_error,
    _ensure_same_model,
    _ensure_same_model_pair_fast,
    _LazyIntExpr,
)
from ..variables import (
    IntVar,
    _BaseVector,
    _BaseDict,
    _BaseMatrixView,
    _MultiplexerInt,
    _VectorElementInt,
)

_CountOutputs = list[bool | Literal] | dict[int, bool | Literal]


@dataclass
class EncodingEvent:
    """Single profiled encoding event."""

    event_id: int
    parent_id: int | None
    kind: str
    label: str | None
    metadata: dict[str, object]
    duration_sec: float = 0.0
    literal_delta: int = 0
    hard_clause_delta: int = 0
    soft_clause_delta: int = 0
    pending_pb_delta: int = 0
    success: bool = True
    _start_ns: int = 0
    _start_top_id: int = 0
    _start_hard: int = 0
    _start_soft: int = 0
    _start_pending_pb: int = 0


class EncodingProfile:
    """Structured encoding profiler with nested event scopes."""

    __slots__ = ("events", "_active_stack", "_next_event_id")

    def __init__(self):
        self.events: list[EncodingEvent] = []
        self._active_stack: list[EncodingEvent] = []
        self._next_event_id = 1

    def begin(
        self,
        model: "Model",
        *,
        kind: str,
        label: str | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> EncodingEvent:
        event = EncodingEvent(
            event_id=self._next_event_id,
            parent_id=self._active_stack[-1].event_id if self._active_stack else None,
            kind=str(kind),
            label=None if label is None else str(label),
            metadata=dict(metadata or {}),
            _start_ns=time.perf_counter_ns(),
            _start_top_id=model._top_id(),
            _start_hard=len(model._hard),
            _start_soft=len(model._soft_store.rows),
            _start_pending_pb=len(model._pending_pb_constraints),
        )
        self._next_event_id += 1
        self._active_stack.append(event)
        return event

    def end(self, model: "Model", event: EncodingEvent, *, success: bool = True) -> None:
        if not self._active_stack or self._active_stack[-1] is not event:
            raise RuntimeError("EncodingProfile stack corruption: ending non-top event.")
        self._active_stack.pop()
        event.duration_sec = max(0.0, (time.perf_counter_ns() - event._start_ns) / 1_000_000_000.0)
        event.literal_delta = int(model._top_id() - event._start_top_id)
        event.hard_clause_delta = int(len(model._hard) - event._start_hard)
        event.soft_clause_delta = int(len(model._soft_store.rows) - event._start_soft)
        event.pending_pb_delta = int(len(model._pending_pb_constraints) - event._start_pending_pb)
        event.success = bool(success)
        self.events.append(event)

    def current_event(self) -> EncodingEvent | None:
        return self._active_stack[-1] if self._active_stack else None

    def _summary(self, key_fn) -> dict[str, dict[str, int | float]]:
        out: dict[str, dict[str, int | float]] = {}
        for ev in self.events:
            key = str(key_fn(ev))
            row = out.setdefault(
                key,
                {
                    "count": 0,
                    "duration_sec": 0.0,
                    "literal_delta": 0,
                    "hard_clause_delta": 0,
                    "soft_clause_delta": 0,
                    "pending_pb_delta": 0,
                    "failures": 0,
                },
            )
            row["count"] = int(row["count"]) + 1
            row["duration_sec"] = float(row["duration_sec"]) + float(ev.duration_sec)
            row["literal_delta"] = int(row["literal_delta"]) + int(ev.literal_delta)
            row["hard_clause_delta"] = int(row["hard_clause_delta"]) + int(ev.hard_clause_delta)
            row["soft_clause_delta"] = int(row["soft_clause_delta"]) + int(ev.soft_clause_delta)
            row["pending_pb_delta"] = int(row["pending_pb_delta"]) + int(ev.pending_pb_delta)
            if not ev.success:
                row["failures"] = int(row["failures"]) + 1
        return out

    def summary_by_kind(self) -> dict[str, dict[str, int | float]]:
        return self._summary(lambda ev: ev.kind)

    def summary_by_label(self) -> dict[str, dict[str, int | float]]:
        return self._summary(lambda ev: ev.label if ev.label is not None else "<none>")


@dataclass(frozen=True, slots=True)
class _NormalizedComparison:
    literals: tuple[Literal, ...]
    weights: tuple[int, ...]
    bound: int
    reduced: ReducedPBBound

    @property
    def comparator(self) -> str:
        return self.reduced.comparator

    def complement(self):
        """Complement an inequality without rebuilding or rescaling its sum."""
        reduced = self.reduced
        if self.comparator == "<=":
            comparator, step = ">=", 1
        elif self.comparator == ">=":
            comparator, step = "<=", -1
        else:
            raise ValueError("An equality has no single-inequality complement.")
        return _NormalizedComparison(
            self.literals,
            self.weights,
            self.bound + step,
            ReducedPBBound(
                reduced.weights,
                comparator,
                reduced.bound + step,
                reduced.total,
                None if reduced.truth is None else not reduced.truth,
            ),
        )

    def for_batch(self):
        reduced = self.reduced
        if self.comparator == ">=":
            return (
                tuple(~lit for lit in self.literals),
                reduced.weights,
                "<=",
                reduced.total - reduced.bound,
            )
        return self.literals, reduced.weights, self.comparator, reduced.bound


@dataclass(frozen=True, slots=True)
class _PendingPB:
    comparison: _NormalizedComparison
    conditions: tuple[Literal, ...]

    def only_if(self, condition):
        return _PendingPB(self.comparison, (*self.conditions, condition))


@dataclass(frozen=True, slots=True)
class _DeferredPBEntry:
    constraint: _PendingPB
    origin_event_id: int | None = None
    origin_kind: str | None = None
    origin_label: str | None = None


def _pb_run_key(comparator, bound, ranges):
    """Canonical runs of equal-weight consecutive signed literal IDs.

    Singletons retain the historical pair form. A longer run is
    (first_literal, weight, length). Sorting is by signed literal.
    """
    runs = []
    for first, last, weight in ranges:
        if (
            runs
            and runs[-1][1] == weight
            and first == runs[-1][0] + (runs[-1][2] if len(runs[-1]) == 3 else 1)
        ):
            start = runs[-1][0]
            runs[-1] = (start, weight, last - start + 1)
        else:
            runs.append((first, weight) if first == last else (first, weight, last - first + 1))
    return comparator, int(bound), tuple(runs)


def _canonical_pb_cache_key(cmp_op, bound, lits, weights):
    pairs = sorted((int(lit), int(weight)) for lit, weight in zip(lits, weights))
    return _pb_run_key(str(cmp_op), bound, ((lit, lit, weight) for lit, weight in pairs))


def _affine_pb_normalization(affine, op):
    """Normalized positive-weight ranges without expanding order domains."""
    constant = -affine.target
    ranges = []
    for owner, coefficient in affine.items:
        first = owner._threshold_lits.start
        last = first + owner.ub - owner.lb - 1
        constant += coefficient * owner.lb
        if coefficient < 0:
            constant += coefficient * (owner.ub - owner.lb)
            first, last = -last, -first
        ranges.append((first, last, abs(coefficient)))
    normalized = normalize_signed_terms(
        ((c, lit) for lit, c in affine.booleans),
        constant,
        flip=lambda lit: ~lit,
        key=lambda lit: (lit.id, lit.polarity),
    )
    comparator, bound = _EncoderDispatch._bound_from_zero_compare(op, normalized.constant)
    return comparator, bound, ranges, normalized.terms


def _affine_pb_cache_key(affine, op):
    comparator, bound, ranges, booleans = _affine_pb_normalization(affine, op)
    return _pb_run_key(
        comparator,
        bound,
        sorted(
            ranges
            + [(lit.id if lit.polarity else -lit.id,) * 2 + (weight,) for weight, lit in booleans]
        ),
    )


class _EncoderDispatch:
    """Internal dispatch for lowering PB/cardinality comparisons."""

    @staticmethod
    def _normalize_pb(lhs: PBExpr, rhs: PBExpr) -> tuple[list[tuple[int, Literal]], int]:
        """Normalize a fully lowered PB difference through the shared PB core."""
        diff = lhs - rhs
        if diff.int_terms:
            raise RuntimeError("Internal PB normalization requires lowered integer terms.")
        normalized = normalize_signed_terms(
            ((term.coefficient, term.literal) for term in diff.terms),
            diff.constant,
            flip=lambda literal: ~literal,
            key=lambda literal: (literal.id, literal.polarity),
        )
        return [(weight, literal) for weight, literal in normalized.terms], normalized.constant

    @staticmethod
    def _bound_from_zero_compare(op: str, const: int) -> tuple[str, int]:
        # Compare normalized sum + const OP 0  =>  sum OP' bound
        # where bound = -const (adjusted for strict ops).
        base = -const
        if op == "<=":
            return ("<=", base)
        if op == "<":
            return ("<=", base - 1)
        if op == ">=":
            return (">=", base)
        if op == ">":
            return (">=", base + 1)
        if op == "==":
            return ("==", base)
        raise ValueError(f"Unsupported comparator {op!r}")

    @staticmethod
    def normalize_comparison(lhs, op, rhs):
        pairs, const = _EncoderDispatch._normalize_pb(lhs, rhs)
        comparator, bound = _EncoderDispatch._bound_from_zero_compare(op, const)
        weights = tuple(w for w, _ in pairs)
        return _NormalizedComparison(
            tuple(lit for _, lit in pairs),
            weights,
            bound,
            reduce_positive_bound(weights, comparator, bound),
        )

    @staticmethod
    def _compile_structured_auto_leq(
        model: "Model", lits: Sequence[int], weights: Sequence[int], bound: int, *, conditions=()
    ) -> ClauseGroup:
        return model._cnfplus_to_clausegroup(
            _ModelPBCompiler._compile_prepared(
                [int(lit) for lit in lits],
                [int(weight) for weight in weights],
                int(bound),
                "<=",
                model._structure_facts,
                model._top_id(),
                conditions=tuple(model._lit_to_dimacs(c) for c in conditions),
            )
        )

    @staticmethod
    def _compile_structured_auto_eq(
        model: "Model", lits: Sequence[int], weights: Sequence[int], bound: int
    ) -> ClauseGroup:
        return model._cnfplus_to_clausegroup(
            _ModelPBCompiler._compile_prepared(
                [int(lit) for lit in lits],
                [int(weight) for weight in weights],
                int(bound),
                "==",
                model._structure_facts,
                model._top_id(),
            )
        )

    _extract_affine_parts = staticmethod(extract_affine_parts)

    @staticmethod
    def _extract_multi_int_affine(model, expr):
        return analyze_affine_side(model, expr).pure()

    _extract_integer_sum_with_bools = staticmethod(extract_integer_sum)

    @staticmethod
    def _flip_op_for_negative_scale(op: str) -> str:
        if op == "<=":
            return ">="
        if op == "<":
            return ">"
        if op == ">=":
            return "<="
        if op == ">":
            return "<"
        if op == "==":
            return "=="
        if op == "!=":
            return "!="
        raise ValueError(f"Unsupported comparator {op!r}")

    @staticmethod
    def _ceil_div(n: int, d: int) -> int:
        assert d > 0
        return -((-n) // d)

    @staticmethod
    def _int_cmp_constraint(x: IntVar, op: str, k: int) -> bool | Literal:
        if op == "==":
            if k < x.lb or k > x.ub:
                return False
            return x == k
        if op == "<=":
            if k < x.lb:
                return False
            if k >= x.ub:
                return True
            return x <= k
        if op == "<":
            if k <= x.lb:
                return False
            if k > x.ub:
                return True
            return x < k
        if op == ">=":
            if k <= x.lb:
                return True
            if k > x.ub:
                return False
            return x >= k
        if op == ">":
            if k < x.lb:
                return True
            if k >= x.ub:
                return False
            return x > k
        raise ValueError(f"Unsupported comparator {op!r}")

    _lit_implies = staticmethod(_append_implication)

    @staticmethod
    def _lit_conj_implies(
        clauses: list[Clause],
        model: "Model",
        left: bool | Literal,
        right: bool | Literal,
        consequent: bool | Literal,
    ) -> None:
        """Append CNF for ``(left and right) -> consequent`` with folding."""
        if isinstance(left, bool):
            if not left:
                return
            _EncoderDispatch._lit_implies(clauses, model, right, consequent)
            return
        if isinstance(right, bool):
            if not right:
                return
            _EncoderDispatch._lit_implies(clauses, model, left, consequent)
            return
        if left is right:
            _EncoderDispatch._lit_implies(clauses, model, left, consequent)
            return
        if left.id == right.id and left.polarity != right.polarity:
            return
        if isinstance(consequent, bool):
            if consequent:
                return
            clauses.append(Clause(model, [~left, ~right]))
            return
        clauses.append(Clause(model, [~left, ~right, consequent]))

    @staticmethod
    def _append_guarded_clause2(
        clauses: list[Clause],
        model: "Model",
        left: bool | Literal,
        right: bool | Literal,
        body: Sequence[Literal],
    ) -> None:
        """Append ``(~left or ~right or body...)`` with constant folding."""
        if isinstance(left, bool):
            if not left:
                return
            if isinstance(right, bool):
                if not right:
                    return
                clauses.append(Clause(model, list(body)))
                return
            clauses.append(Clause(model, [~right, *body]))
            return
        if isinstance(right, bool):
            if not right:
                return
            clauses.append(Clause(model, [~left, *body]))
            return
        if left is right:
            clauses.append(Clause(model, [~left, *body]))
            return
        if left.id == right.id and left.polarity != right.polarity:
            return
        clauses.append(Clause(model, [~left, ~right, *body]))

    @staticmethod
    def _negate_bool_or_lit(x: bool | Literal) -> bool | Literal:
        if isinstance(x, bool):
            return not x
        return ~x

    @staticmethod
    def _build_unary_sum_ge_ladder(
        model: "Model",
        left_desc: Sequence[bool | Literal],
        right_desc: Sequence[bool | Literal],
        *,
        thresholds=None,
        shared=False,
    ) -> tuple[list[Clause], _CountOutputs]:
        total = len(left_desc) + len(right_desc)
        requested = range(1, total + 1) if thresholds is None else thresholds
        clauses, outputs = merge_thresholds(
            model,
            [left_desc, right_desc],
            requested,
            shared=shared,
        )
        if thresholds is None:
            return clauses, [True, *outputs.values()]
        return clauses, outputs

    @staticmethod
    def _addition_domain_cuts(model, x, y, z, target, *, equality=False):
        clauses = []
        if z.ub + target < x.ub + y.ub:
            clauses.extend(
                _EncoderDispatch._compile_bivariate_int(
                    model,
                    x,
                    1,
                    y,
                    1,
                    z.ub + target,
                    "<=",
                )._enforcement_rows()
            )
        if equality and z.lb + target > x.lb + y.lb:
            clauses.extend(
                _EncoderDispatch._compile_bivariate_int(
                    model,
                    x,
                    1,
                    y,
                    1,
                    z.lb + target,
                    ">=",
                )._enforcement_rows()
            )
        return clauses

    @staticmethod
    def _extract_integer_comparison(lhs, rhs):
        left, right = lhs.pure(), rhs.pure()
        if left is None or right is None:
            return None
        coefficients = {}
        for side, sign in ((left, 1), (right, -1)):
            for variable, coefficient in side[0]:
                previous = coefficients.get(id(variable), (variable, 0))[1]
                coefficients[id(variable)] = variable, previous + sign * coefficient
        items = [(v, c) for v, c in coefficients.values() if c]
        return items, right[1] - left[1]

    @staticmethod
    def _extract_addition(extracted, op):
        if extracted is None:
            return None
        items, target = extracted
        if op in (">=", ">") or (op == "==" and sum(c == -1 for _, c in items) == 2):
            items = [(v, -c) for v, c in items]
            target = -target
            op = {">=": "<=", ">": "<", "==": "=="}[op]
        if op == "<":
            target -= 1
        positive = sorted((v for v, c in items if c == 1), key=lambda v: v.name)
        negative = [v for v, c in items if c == -1]
        if len(items) != 3 or len(positive) != 2 or len(negative) != 1:
            return None
        return positive[0], positive[1], negative[0], target

    @staticmethod
    def _try_unary_adder_eq_fastpath(
        model: "Model", lhs: AffineSide, op: str, rhs: AffineSide, *, shared=False
    ) -> ClauseGroup | None:
        """Compile shifted addition using direct thresholds or a unary merge."""
        if op != "==":
            return None
        addition = _EncoderDispatch._extract_addition(
            _EncoderDispatch._extract_integer_comparison(lhs, rhs), op
        )
        if addition is None:
            return None
        x, y, z, target = addition
        coeff_items = [(x, 1), (y, 1), (z, -1)]
        # Compact ladder uses (ub-lb) threshold bits.
        nx = len(x._threshold_lits)
        ny = len(y._threshold_lits)
        nz = len(z._threshold_lits)
        # Relation on ladder-count variables.
        # For affine relation lhs == rhs with coeffs built over values:
        #   sum(c_i * (cnt_i + lb_i)) + (loff - roff) == 0
        # -> sum(c_i * cnt_i) == - (sum(c_i * lb_i) + (loff - roff))
        delta = target - x.lb - y.lb + z.lb
        # Up to 32 values per operand: favor stronger propagation and no auxiliaries.
        if max(nx, ny, nz) <= 31:
            return _EncoderDispatch._compile_addition_eq_direct(model, x, y, z, delta)
        if addition_encoding(nx, ny, nz, delta, equality=True) == "general":
            return compile_sum(model, coeff_items, -delta, "==")

        nsum = nx + ny
        lo = max(0, min(nsum + 1, delta))
        hi = min(nsum + 1, max(0, delta + nz + 1))
        clauses, ge = _EncoderDispatch._build_unary_sum_ge_ladder(
            model,
            x._threshold_lits,
            y._threshold_lits,
            thresholds=range(max(1, lo), min(nsum, hi) + 1),
            shared=shared,
        )
        # Channel boundary-inclusive cuts for exact equality with affine shift.
        # sum_ge(r) <-> z_count_ge(r - c_target), for r in [0, nsum+1]
        for r in range(lo, hi + 1):
            if r <= 0:
                sum_ge_r: bool | Literal = True
            elif r > nsum:
                sum_ge_r = False
            else:
                sum_ge_r = ge[r]

            # S - T == delta  =>  T == S - delta
            t = r - delta
            if t <= 0:
                z_ge_t: bool | Literal = True
            elif t > nz:
                z_ge_t = False
            else:
                z_ge_t = _EncoderDispatch._int_cmp_constraint(z, ">=", z.lb + t)

            _EncoderDispatch._lit_implies(clauses, model, sum_ge_r, z_ge_t)
            _EncoderDispatch._lit_implies(clauses, model, z_ge_t, sum_ge_r)

        clauses.extend(
            _EncoderDispatch._addition_domain_cuts(model, x, y, z, target, equality=True)
        )
        return ClauseGroup(model, clauses)

    @staticmethod
    def _compile_addition_eq_direct(model, x, y, z, delta):
        """Encode addition with no auxiliaries, using minimal violating triples."""
        rows = [list(variable._threshold_ids()) for variable in (x, y, z)]
        # x_count + y_count - z_count == delta. Complement z so all
        # three counts increase in the same direction.
        rows[2] = [-lit for lit in reversed(rows[2])]
        bound = delta + len(rows[2])
        total = sum(map(len, rows))
        clauses = []
        for chains, limit in (
            (rows, bound),
            ([[-lit for lit in reversed(row)] for row in rows], total - bound),
        ):
            if limit < 0:
                return ClauseGroup._from_dimacs_trusted(model, [[]])
            if limit >= total:
                continue
            chains = sorted(chains, key=len)
            a, b, c = map(len, chains)
            # Each triple sums to limit+1: these are precisely the minimal
            # violations of the bound. Count zero is constant true.
            for i in range(a + 1):
                for j in range(max(0, limit + 1 - i - c), min(b, limit + 1 - i) + 1):
                    k = limit + 1 - i - j
                    clauses.append(
                        [-row[count - 1] for row, count in zip(chains, (i, j, k)) if count]
                    )
        return ClauseGroup._from_dimacs_trusted(model, clauses)

    @staticmethod
    def _normalize_bivariate_to_leq(
        a: int, b: int, c: int, op: str
    ) -> tuple[list[tuple[int, int, int, str]], bool] | None:
        """Normalize ``a*x + b*y op c`` into one or more ``<=`` obligations.

        Returns a list of tuples ``(a, b, c, '<=')``. ``None`` means unsupported.
        """
        if op == "<=":
            return [(a, b, c, "<=")], False
        if op == "<":
            return [(a, b, c - 1, "<=")], False
        if op == ">=":
            return [(-a, -b, -c, "<=")], False
        if op == ">":
            return [(-a, -b, -c - 1, "<=")], False
        if op == "==":
            return [(a, b, c, "<="), (-a, -b, -c, "<=")], True
        return None

    @staticmethod
    def _solve_bivariate_branch_on_second(b: int, op: str, rhs_val: int) -> tuple[str, int] | bool:
        """Solve ``b*y OP rhs_val`` into a comparator on ``y``.

        Returns ``(op_y, k)`` for a constraint ``y op_y k`` or a boolean if the
        branch is trivially true/false.
        """
        if b == 0:
            return (
                (0 <= rhs_val)
                if op == "<="
                else (0 < rhs_val)
                if op == "<"
                else (0 >= rhs_val)
                if op == ">="
                else (0 > rhs_val)
                if op == ">"
                else (0 == rhs_val)
                if op == "=="
                else (_ for _ in ()).throw(ValueError(f"Unsupported comparator {op!r}"))
            )
        if b < 0:
            return _EncoderDispatch._solve_bivariate_branch_on_second(
                -b, _EncoderDispatch._flip_op_for_negative_scale(op), -rhs_val
            )

        # b > 0
        if op == "<=":
            return ("<=", rhs_val // b)
        if op == "<":
            return ("<", _EncoderDispatch._ceil_div(rhs_val, b))
        if op == ">=":
            return (">=", _EncoderDispatch._ceil_div(rhs_val, b))
        if op == ">":
            return (">", rhs_val // b)
        if op in ("==", "!="):
            if rhs_val % b != 0:
                return op == "!="
            return op, rhs_val // b
        raise ValueError(f"Unsupported comparator {op!r}")

    @staticmethod
    def _emit_univariate_affine_gated(
        clauses: list[Clause],
        model: "Model",
        antecedent: bool | Literal,
        x: IntVar,
        a: int,
        op: str,
        c_target: int,
    ) -> bool:
        """Append CNF for ``antecedent -> (a*x op c_target)`` without helper vars."""
        branch = _EncoderDispatch._solve_bivariate_branch_on_second(a, op, c_target)
        if isinstance(branch, bool):
            _EncoderDispatch._lit_implies(clauses, model, antecedent, branch)
            return True

        x_op, k = branch
        if x_op == "!=":
            if x.lb <= k <= x.ub:
                body = [~atom for atom in x._exact_value_atoms(k)]
                _EncoderDispatch._append_guarded_clause2(clauses, model, antecedent, True, body)
        elif x_op == "==":
            for comparison in (">=", "<="):
                lit = _EncoderDispatch._int_cmp_constraint(x, comparison, k)
                _EncoderDispatch._lit_implies(clauses, model, antecedent, lit)
        else:
            lit = _EncoderDispatch._int_cmp_constraint(x, x_op, k)
            _EncoderDispatch._lit_implies(clauses, model, antecedent, lit)
        return True

    @staticmethod
    def _can_share_reified_count(model, literals, bound, indicator):
        if model._known_amo_groups or model._known_eo_groups:
            return False
        ids = {literal.id for literal in literals}
        if len(ids) != len(literals) or indicator.id in ids:
            return False
        variables, clauses = reified_equality_lower_bound(len(literals), bound)

        # Exact shared thresholds propagate in both directions. Allow a
        # bounded auxiliary trade-off when their total encoding size is
        # no larger than the separate guarded encodings.
        def acceptable(gate_clauses):
            auxiliaries = gate_clauses // 3
            return (
                gate_clauses + 3 + auxiliaries <= variables + clauses
                and not policy.exceeds_limits(states=max(0, auxiliaries - variables))
            )

        count = len(literals)
        return acceptable(count_clause_upper(count, [bound, bound + 1])) or acceptable(
            reified_count_clause_upper(count, bound)
        )

    @staticmethod
    def _try_reify_weighted(model, constraint, indicator, *, normalized=None):
        lhs, rhs, op = constraint._lhs, constraint._rhs, constraint._op
        if lhs.int_terms or rhs.int_terms or op not in ("<=", "<", ">=", ">"):
            return None
        if normalized is None:
            model._validate_integral_pbexpr(lhs)
            model._validate_integral_pbexpr(rhs)
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        reduced = normalized.reduced
        if (
            reduced.truth is not None
            or len(normalized.literals) < 3
            or all(w == 1 for w in reduced.weights)
        ):
            return None
        literals = [model._lit_to_dimacs(lit) for lit in normalized.literals]
        ids = {abs(lit) for lit in literals}
        # Preserve specialized integer and overlapping-input guard paths.
        if any(
            i in model._intvar_threshold_owner_by_litid
            or i in model._binary_int_bits
            or i in model._intvar_eq_owner_by_litid
            or -i in model._intvar_eq_owner_by_litid
            for i in ids
        ):
            return None
        if any(lit.id in ids for lit in (indicator, *constraint._conditions)):
            return None
        weights, bound = reduced.weights, reduced.bound
        if reduced.comparator == ">=":
            literals = [-lit for lit in literals]
            bound = reduced.total - bound
        complement = reduced.total - bound - 1
        # Direct zero-bound constraints should stay direct.
        if min(bound, complement) <= 0:
            return None
        # A predicate and its complement share the same private literal.
        pos_key = _canonical_pb_cache_key("<=", bound, literals, weights)
        neg_key = _canonical_pb_cache_key("<=", complement, [-lit for lit in literals], weights)
        invert = neg_key < pos_key
        key = ("pb_predicate", min(pos_key, neg_key))

        def define(predicate):
            flag = ~predicate if invert else predicate
            positive = _EncoderDispatch.compile_lowered(
                model,
                lhs,
                op,
                rhs,
                normalized=normalized,
                conditions=(flag,),
            )
            opposite = constraint._negated()
            negative = _EncoderDispatch.compile_lowered(
                model,
                opposite._lhs,
                opposite._op,
                opposite._rhs,
                normalized=normalized.complement(),
                conditions=(~flag,),
            )
            return positive & negative

        predicate = model.canonical_internal_bool(key, definition=define)
        dim = model._lit_to_dimacs(~predicate if invert else predicate)
        flag = model._lit_to_dimacs(indicator)
        conditions = [model._lit_to_dimacs(c) for c in constraint._conditions]
        # flag <-> (all conditions -> predicate).
        return ClauseGroup._from_dimacs_trusted(
            model,
            (
                (dim, -flag, *(-c for c in conditions)),
                (flag, -dim),
                *((flag, c) for c in conditions),
            ),
        )

    @staticmethod
    def _try_reify_cardinality(model, constraint, indicator, *, normalized=None):
        if constraint._op not in ("<=", "<", ">=", ">", "=="):
            return None
        if constraint._conditions:
            return None
        if normalized is None:
            lhs = model._lower_hard_pb(constraint._lhs)
            rhs = model._lower_hard_pb(constraint._rhs)
            normalized = _EncoderDispatch.normalize_comparison(lhs, constraint._op, rhs)
        comparison, bound = normalized.comparator, normalized.bound
        if len(normalized.literals) < 2 or any(weight != 1 for weight in normalized.weights):
            return None
        literals = list(normalized.literals)
        if any(literal.id in model._intvar_threshold_owner_by_litid for literal in literals):
            return None
        if comparison == ">=" or (comparison == "==" and bound > len(literals) // 2):
            literals = [~literal for literal in literals]
            bound = len(literals) - bound
            comparison = "<=" if comparison == ">=" else "=="
        if comparison not in ("<=", "=="):
            return None
        if bound != 1:
            if comparison != "==" or not 1 < bound < len(literals) - 1:
                return None
            if not _EncoderDispatch._can_share_reified_count(model, literals, bound, indicator):
                return None
        thresholds = [bound, bound + 1] if comparison == "==" else [bound + 1]
        # Keep the narrow rank network at small arities and for aliased
        # inputs or an indicator that overlaps an input.
        if (
            bound == 1
            and len(literals) >= 128
            and len({literal.id for literal in literals if literal.id != indicator.id})
            == len(literals)
        ):
            clauses, outputs = merge_thresholds(
                model,
                [[lit] for lit in literals],
                thresholds,
                shared=True,
                _regional=True,
            )
        else:
            clauses, outputs = _EncoderDispatch._build_sequential_ge_counter(
                model,
                literals,
                thresholds=thresholds,
                shared=True,
            )
        below_next = _EncoderDispatch._negate_bool_or_lit(outputs[bound + 1])
        _EncoderDispatch._lit_implies(clauses, model, indicator, below_next)
        if comparison == "==":
            _EncoderDispatch._lit_implies(clauses, model, indicator, outputs[bound])
            _EncoderDispatch._lit_conj_implies(
                clauses, model, outputs[bound], below_next, indicator
            )
        else:
            _EncoderDispatch._lit_implies(clauses, model, below_next, indicator)
        return ClauseGroup(model, clauses)

    @staticmethod
    def _extract_unit_bool_sum_affine(model, expr):
        return analyze_affine_side(model, expr).count

    @staticmethod
    def _emit_sum_le_gated_conj(
        clauses: list[Clause],
        model: "Model",
        left: bool | Literal,
        right: bool | Literal,
        lits: Sequence[Literal],
        bound: int,
        ge_cache: _CountOutputs | None,
    ) -> _CountOutputs | None:
        """Append CNF for ``(left and right) -> (sum(lits) <= bound)``."""
        n = len(lits)
        if bound >= n:
            return ge_cache
        if bound < 0:
            _EncoderDispatch._lit_conj_implies(clauses, model, left, right, False)
            return ge_cache
        if bound == 0:
            for lit in lits:
                _EncoderDispatch._append_guarded_clause2(clauses, model, left, right, [~lit])
            return ge_cache
        if bound == n - 1:
            _EncoderDispatch._append_guarded_clause2(
                clauses, model, left, right, [~lit for lit in lits]
            )
            return ge_cache
        if ge_cache is None:
            seq_clauses, ge_cache = _EncoderDispatch._build_sequential_ge_counter(model, lits)
            clauses.extend(seq_clauses)
        ge_lit = ge_cache[bound + 1]
        if isinstance(ge_lit, bool):
            _EncoderDispatch._lit_conj_implies(clauses, model, left, right, not ge_lit)
        else:
            _EncoderDispatch._lit_conj_implies(clauses, model, left, right, ~ge_lit)
        return ge_cache

    @staticmethod
    def _emit_sum_ge_gated_conj(
        clauses: list[Clause],
        model: "Model",
        left: bool | Literal,
        right: bool | Literal,
        lits: Sequence[Literal],
        threshold: int,
        ge_cache: _CountOutputs | None,
    ) -> _CountOutputs | None:
        """Append CNF for ``(left and right) -> (sum(lits) >= threshold)``."""
        n = len(lits)
        if threshold <= 0:
            return ge_cache
        if threshold > n:
            _EncoderDispatch._lit_conj_implies(clauses, model, left, right, False)
            return ge_cache
        if threshold == n:
            for lit in lits:
                _EncoderDispatch._append_guarded_clause2(clauses, model, left, right, [lit])
            return ge_cache
        if threshold == 1:
            _EncoderDispatch._append_guarded_clause2(clauses, model, left, right, list(lits))
            return ge_cache
        if ge_cache is None:
            seq_clauses, ge_cache = _EncoderDispatch._build_sequential_ge_counter(model, lits)
            clauses.extend(seq_clauses)
        ge_lit = ge_cache[threshold]
        _EncoderDispatch._lit_conj_implies(clauses, model, left, right, ge_lit)
        return ge_cache

    @staticmethod
    def _sum_le_bound_is_direct(n: int, bound: int) -> bool:
        return bound >= n or bound < 0 or bound == 0 or bound == n - 1

    @staticmethod
    def _sum_ge_threshold_is_direct(n: int, threshold: int) -> bool:
        return threshold <= 0 or threshold > n or threshold == n or threshold == 1

    @staticmethod
    def _try_boolsum_bigm_fastpath(
        model: "Model", lhs: AffineSide, op: str, rhs: AffineSide
    ) -> ClauseGroup | None:
        """Encode a Boolean count with one unrestricted and one gated bound."""
        if op not in ("<=", "<", ">=", ">"):
            return None

        def compile_oriented(left, comparison, right):
            if comparison not in ("<=", "<"):
                return None
            count = left.count
            affine = right.singleton
            if count is None or affine is None:
                return None
            literals, offset = count
            if not literals:
                return None
            flag, coefficient, constant = affine
            if comparison == "<":
                constant -= 1
            false_bound = constant - offset
            true_bound = false_bound + coefficient
            lower, upper = min(false_bound, true_bound), max(false_bound, true_bound)
            if upper < len(literals):
                return None
            if lower >= len(literals):
                return ClauseGroup(model, [])
            gate = ~flag if false_bound < true_bound else flag
            if lower < 0:
                return ClauseGroup(model, [Clause(model, [~gate])])
            if lower == 0:
                return ClauseGroup(
                    model, [Clause(model, [~literal, ~gate]) for literal in literals]
                )
            if lower == len(literals) - 1:
                return ClauseGroup(
                    model, [Clause(model, [~literal for literal in literals] + [~gate])]
                )
            return _EncoderDispatch._compile_structured_auto_leq(
                model,
                [model._lit_to_dimacs(literal) for literal in literals],
                [1] * len(literals),
                lower,
            ).only_if(gate)

        result = compile_oriented(lhs, op, rhs)
        if result is not None:
            return result
        swapped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<"}
        return compile_oriented(rhs, swapped[op], lhs)

    @staticmethod
    def _try_integer_sum_bigm_fastpath(model, lhs, op, rhs):
        """Split a domain-extremal branch from an unconditional integer bound."""
        if op not in ("<=", "<", ">=", ">"):
            return None

        def oriented(main, comparison, affine):
            indicator = affine.singleton
            if indicator is None:
                return None
            extracted = main.pure()
            if extracted is None:
                return None
            items, offset = extracted
            if len(items) < 2:
                return None
            flag, weight, constant = indicator
            sign = 1 if comparison in ("<=", "<") else -1
            strict = int(comparison in ("<", ">"))
            minimum = sign * offset + sum(
                sign * c * (x.lb if sign * c > 0 else x.ub) for x, c in items
            )
            false_bound = sign * constant - strict
            true_bound = false_bound + sign * weight
            lower, upper = sorted((false_bound, true_bound))
            if lower != minimum or upper == lower:
                return None
            gate = ~flag if false_bound == lower else flag
            # Both branches obey the relaxed bound. The tighter branch equals
            # the domain minimum, so every term must attain its endpoint.
            base = _EncoderDispatch.compile(
                model,
                main.expr * sign,
                "<=",
                PBExpr.from_item(upper),
            )
            # Only mutate a private copy of a concrete CNF. Preserve the
            # existing deferred composition path for other group types.
            concrete = type(base) is ClauseGroup
            group = base._copy() if concrete else base
            for x, coefficient in items:
                endpoint = x.lb if sign * coefficient > 0 else x.ub
                clause = (x == endpoint).only_if(gate)
                if concrete:
                    group.extend(clause, inplace=True)
                else:
                    group = group & clause
            return group

        result = oriented(lhs, op, rhs)
        if result is not None:
            return result
        flipped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<"}
        return oriented(rhs, flipped[op], lhs)

    @staticmethod
    def _int_boolsum_cuts(x, coefficient, bound, comparison, count):
        if comparison == ">=":
            # Complement the Boolean count to normalize to <=.
            coefficient, bound = -coefficient, count - bound
        bound -= coefficient * (x.lb if coefficient > 0 else x.ub)
        for k, limit in affine_leq_cuts(x.ub - x.lb, abs(coefficient), count, 1, bound):
            condition = _EncoderDispatch._int_cmp_constraint(
                x,
                ">=" if coefficient > 0 else "<=",
                x.lb + k if coefficient > 0 else x.ub - k,
            )
            yield condition, limit if comparison == "<=" else count - limit

    @staticmethod
    def _emit_int_boolsum_le_gated(
        clauses: list[Clause],
        model: "Model",
        antecedent: bool | Literal,
        x: IntVar,
        a: int,
        bool_lits: Sequence[Literal],
        bound: int,
        ge_cache: _CountOutputs | None,
    ) -> _CountOutputs | None:
        """Append CNF for ``antecedent -> (a*x + sum(bool_lits) <= bound)``."""
        for cond, rhs_bound in _EncoderDispatch._int_boolsum_cuts(
            x, a, bound, "<=", len(bool_lits)
        ):
            ge_cache = _EncoderDispatch._emit_sum_le_gated_conj(
                clauses, model, antecedent, cond, bool_lits, rhs_bound, ge_cache
            )
        return ge_cache

    @staticmethod
    def _emit_int_boolsum_ge_gated(
        clauses: list[Clause],
        model: "Model",
        antecedent: bool | Literal,
        x: IntVar,
        a: int,
        bool_lits: Sequence[Literal],
        bound: int,
        ge_cache: _CountOutputs | None,
    ) -> _CountOutputs | None:
        """Append CNF for ``antecedent -> (a*x + sum(bool_lits) >= bound)``."""
        for cond, rhs_threshold in _EncoderDispatch._int_boolsum_cuts(
            x, a, bound, ">=", len(bool_lits)
        ):
            ge_cache = _EncoderDispatch._emit_sum_ge_gated_conj(
                clauses, model, antecedent, cond, bool_lits, rhs_threshold, ge_cache
            )
        return ge_cache

    @staticmethod
    def _try_mixed_int_boolsum_bigm_fastpath(
        model: "Model", lhs: AffineSide, op: str, rhs: AffineSide, *, shared=False
    ) -> ClauseGroup | None:
        """Detect and compile ``a*x + sum(unit-bools) OP k + m*lit``.

        Supports the ``<=, <, >=, >`` families by enumerating ladder cuts of
        the IntVar side and pushing gated bounds on the unit-bool sum.
        """
        if op not in ("<=", "<", ">=", ">"):
            return None

        def compile_oriented(
            main_expr: AffineSide, cmp_op: str, affine_expr: AffineSide
        ) -> ClauseGroup | None:
            right = affine_expr.singleton
            if right is None:
                return None
            left = main_expr.integer_and_units()
            if left is None:
                return None
            x, a, bool_lits, c_left = left
            lit, mcoef, c_right = right

            if cmp_op == "<":
                cmp_op = "<="
                c_right -= 1
            elif cmp_op == ">":
                cmp_op = ">="
                c_right += 1

            # a*x + sum + c_left OP c_right + mcoef*lit
            # -> a*x + sum OP (c_right - c_left) + mcoef*lit
            base = c_right - c_left
            # ``~lit`` selects the zero contribution and ``lit`` selects
            # the full ``mcoef`` contribution, regardless of lit polarity.
            b_false = base
            b_true = base + mcoef

            minimum = min(a * x.lb, a * x.ub)
            maximum = max(a * x.lb, a * x.ub) + len(bool_lits)
            if cmp_op == "<=":
                false_free, true_free = b_false >= maximum, b_true >= maximum
            else:
                false_free, true_free = b_false <= minimum, b_true <= minimum
            if false_free and true_free:
                return ClauseGroup(model, [])
            if false_free or true_free:
                gate = lit if false_free else ~lit
                bound = b_true if false_free else b_false
                return _EncoderDispatch.compile(
                    model, main_expr.expr, cmp_op, PBExpr.from_item(bound + c_left)
                ).only_if(gate)

            thresholds = set()
            direct = (
                _EncoderDispatch._sum_le_bound_is_direct
                if cmp_op == "<="
                else _EncoderDispatch._sum_ge_threshold_is_direct
            )
            for bound in (b_false, b_true):
                for _, cut in _EncoderDispatch._int_boolsum_cuts(
                    x, a, bound, cmp_op, len(bool_lits)
                ):
                    if not direct(len(bool_lits), cut):
                        thresholds.add(cut + 1 if cmp_op == "<=" else cut)
            cost = count_clause_upper(len(bool_lits), thresholds)
            if policy.exceeds_limits(clauses=cost):
                return None
            ge_cache: _CountOutputs | None
            clauses, ge_cache = _EncoderDispatch._build_sequential_ge_counter(
                model,
                bool_lits,
                thresholds=thresholds,
                shared=shared,
            )
            if cmp_op == "<=":
                emit = _EncoderDispatch._emit_int_boolsum_le_gated
                true_tighter = b_true < b_false
            else:
                emit = _EncoderDispatch._emit_int_boolsum_ge_gated
                true_tighter = b_true > b_false
            # Both branches imply the looser bound. These enforcement cuts
            # refer only to inputs and exact, shared count thresholds.
            loose, tight = (b_false, b_true) if true_tighter else (b_true, b_false)
            ge_cache = emit(clauses, model, True, x, a, bool_lits, loose, ge_cache)
            if loose != tight:
                emit(
                    clauses, model, lit if true_tighter else ~lit, x, a, bool_lits, tight, ge_cache
                )
            return ClauseGroup(model, clauses)

        out = compile_oriented(lhs, op, rhs)
        if out is not None:
            return out

        # Swapped orientation:
        #   main <= affine  handled above
        #   main >= affine  <=> affine <= main
        swapped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<"}
        out = compile_oriented(rhs, swapped[op], lhs)
        if out is not None:
            return out
        return None

    @staticmethod
    def _try_nonnegative_zero_leq_fastpath(
        model: "Model", lhs: PBExpr, op: str, rhs: PBExpr, *, normalized=None
    ) -> ClauseGroup | None:
        """Force positive-weight literals false, retaining only strongest order cuts."""
        if op not in ("<=", "<"):
            return None
        if lhs.int_terms or rhs.int_terms:
            affine = semantic_affine_pair(lhs, rhs)
            if affine is None:
                return None
            _, bound, _, affine_booleans = _affine_pb_normalization(affine, op)
            if bound != 0:
                return None
            return ClauseGroup(
                model,
                [
                    *(Clause(model, [~lit]) for _, lit in affine_booleans),
                    *(Clause(model, [x <= x.lb if c > 0 else x >= x.ub]) for x, c in affine.items),
                ],
            )
        if normalized is None:
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        if normalized.comparator != "<=" or normalized.bound != 0 or not normalized.literals:
            return None
        booleans: dict[int, Literal] = {}
        cuts: dict[tuple[int, bool], tuple[int, Literal]] = {}
        for lit in normalized.literals:
            info = model._intvar_threshold_owner_by_litid.get(lit.id)
            if info is None:
                booleans[model._lit_to_dimacs(lit)] = lit
                continue
            owner, index = info
            key = (id(owner), lit.polarity)
            previous = cuts.get(key)
            if previous is None or (index < previous[0] if lit.polarity else index > previous[0]):
                cuts[key] = (index, lit)
        # Domain clauses propagate each retained cut through its threshold chain.
        forced = list(booleans.values())
        forced.extend(lit for _index, lit in cuts.values())
        return ClauseGroup(model, [Clause(model, [~lit]) for lit in forced])

    @staticmethod
    def _build_sequential_ge_counter(
        model: "Model",
        lits: Sequence[Literal],
        *,
        thresholds=None,
        shared=False,
        packed=False,
    ) -> tuple[list[Clause] | ClauseStorage, _CountOutputs]:
        requested = range(1, len(lits) + 1) if thresholds is None else thresholds
        clauses, outputs = count_thresholds(
            model,
            lits,
            requested,
            shared=shared,
            packed=packed,
        )
        if thresholds is None:
            return clauses, [True, *outputs.values()]
        return clauses, outputs

    @staticmethod
    def _try_weighted_sum_eq_fastpath(
        model: "Model", lhs: AffineSide, op: str, rhs: AffineSide
    ) -> ClauseGroup | None:
        """Encode IntVar == weighted Boolean sum with our smaller construction."""
        if op != "==":
            return None

        for integer, side in ((lhs, rhs), (rhs, lhs)):
            expression = side.expr
            if expression.int_terms:
                continue
            affine = integer.pure()
            if affine is None or len(affine[0]) != 1:
                continue
            ((total, coefficient),) = affine[0]
            if coefficient != 1 or total.lb != 0 or affine[1] or expression.constant:
                continue
            if len(expression.terms) < 2 or any(
                term.coefficient <= 0 or term.literal.id in model._intvar_threshold_owner_by_litid
                for term in expression.terms
            ):
                continue
            lits = [model._lit_to_dimacs(term.literal) for term in expression.terms]
            weights = [int(term.coefficient) for term in expression.terms]
            if all(weight == 1 for weight in weights):
                continue  # The existing unit-sum fastpath owns this case.

            if lhs.expr.int_terms or rhs.expr.int_terms:
                semantic = semantic_affine_pair(lhs.expr, rhs.expr)
                if semantic is None:
                    continue
                cache_key = _affine_pb_cache_key(semantic, "==")
            else:
                pairs, constant = _EncoderDispatch._normalize_pb(lhs.expr, rhs.expr)
                cache_key = _canonical_pb_cache_key(
                    "==",
                    -constant,
                    [model._lit_to_dimacs(lit) for _, lit in pairs],
                    [weight for weight, _ in pairs],
                )
            cached = model._pb_clause_cache.get(cache_key)
            if cached is not None:
                return cached.materialize()

            available, groups = set(lits), []
            used: set[int] = set()
            complete = (
                tuple(group) for group, full in model._structure_facts.eo.project(available) if full
            )
            for group in sorted(complete, key=lambda g: (-len(g), g)):
                if not used.intersection(map(abs, group)):
                    groups.append(group)
                    used.update(map(abs, group))
            plans = _weighted_sum.plan_candidates(lits, weights, total.ub, groups)
            plans, possible = _weighted_sum.bounded_candidates(plans)
            if not plans:
                continue

            # Candidates share these cached predicates and the same private
            # ID range. Losing clauses and auxiliary IDs never enter the model.
            values = {value: model._lit_to_dimacs(total == value) for value in possible}
            thresholds = [model._lit_to_dimacs(lit) for lit in total._threshold_lits]
            cnf = _weighted_sum.encode_best(plans, thresholds, model._top_id(), values)
            if cnf is None:
                continue
            model._debug(
                model.DEBUG_COMPILE,
                f"encode path=fast_weighted_sum_eq clauses={len(cnf.clauses)}",
            )
            result = model._cnfplus_to_clausegroup(cnf)
            model._pb_clause_cache[cache_key] = CompiledConstraint.from_group(result)
            return result
        return None

    @staticmethod
    def _try_int_equals_unit_bool_sum_fastpath(
        model: "Model", lhs: AffineSide, op: str, rhs: AffineSide, *, shared=False
    ) -> ClauseGroup | None:
        """Detect and compile ``IntVar + c1 OP sum(unit-bools) + c2``.

        Supports ``OP in {==, <=, >=, <, >}`` using directional channeling:
            * ``==``: both directions
            * ``<=``: ``x>=k -> sum>=r``
            * ``>=``: ``sum>=r -> x>=k``
        Strict forms are normalized to non-strict by shifting the integer side:
            * ``x < sum``  ->  ``x + 1 <= sum``
            * ``x > sum``  ->  ``x >= sum + 1``

        Uses a reusable bool-count threshold ladder for ``sum>=r`` states and
        channels these with ladder thresholds. Avoids PB/Card encoders for this
        pattern.
        """
        if op not in ("==", "<=", ">=", "<", ">"):
            return None

        def try_orient(
            int_items: list[tuple[IntVar, int]],
            int_off: int,
            bool_expr: AffineSide,
            cmp_op: str,
        ) -> ClauseGroup | None:
            if len(int_items) != 1:
                return None
            x, a = int_items[0]
            if a != 1:
                return None
            ext = bool_expr.count
            if ext is None:
                return None
            bool_lits, bool_off = ext

            # x + int_off == sum(bool_lits) + bool_off
            shift = bool_off - int_off
            eff_op = cmp_op
            if eff_op == "<":
                # x < sum  <=>  x+1 <= sum
                eff_op = "<="
                shift -= 1
            elif eff_op == ">":
                # x > sum  <=>  x >= sum+1
                eff_op = ">="
                shift += 1
            n = len(bool_lits)
            # Outside the count's range, the nearest boundary cut propagates
            # through the integer ladder; the remaining cuts are redundant.
            lo = max(x.lb, min(x.ub + 1, shift))
            hi = min(x.ub + 1, max(x.lb, shift + n + 1))
            thresholds = range(max(1, lo - shift), min(n, hi - shift) + 1)
            cost = count_clause_upper(n, thresholds) + 2 * len(thresholds) + 2
            if policy.exceeds_limits(clauses=cost):
                items = [(x, 1)] + [(model.as_int(lit), -1) for lit in bool_lits]
                return compile_binary_sum(model, items, shift - x.lb, eff_op)
            clauses, ge = _EncoderDispatch._build_sequential_ge_counter(
                model, bool_lits, thresholds=thresholds, shared=shared, packed=not shared
            )
            for k in range(lo, hi + 1):
                x_ge_k = _EncoderDispatch._int_cmp_constraint(x, ">=", k)
                r = k - shift
                if r <= 0:
                    sum_ge_r: bool | Literal = True
                elif r > n:
                    sum_ge_r = False
                else:
                    sum_ge_r = ge[r]
                if eff_op in ("==", "<="):
                    _EncoderDispatch._lit_implies(clauses, model, x_ge_k, sum_ge_r)
                if eff_op in ("==", ">="):
                    _EncoderDispatch._lit_implies(clauses, model, sum_ge_r, x_ge_k)

            if isinstance(clauses, ClauseStorage):
                return ClauseGroup._from_dimacs_trusted(model, clauses)
            return ClauseGroup(model, clauses)

        left = lhs.pure()
        if left is not None:
            litems, loff = left
            out = try_orient(litems, loff, rhs, op)
            if out is not None:
                return out

        right = rhs.pure()
        if right is not None:
            ritems, roff = right
            # sum OP int  <=>  int flip(OP) sum.
            swapped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<", "==": "=="}
            out = try_orient(ritems, roff, lhs, swapped[op])
            if out is not None:
                return out

        return None

    @staticmethod
    def _compile_bivariate_int(
        model: "Model",
        x: IntVar,
        a: int,
        y: IntVar,
        b: int,
        c_target: int,
        op: str,
    ) -> ClauseGroup | None:
        """Compile an already recognized ``a*x + b*y OP c_target`` relation."""
        normalized = _EncoderDispatch._normalize_bivariate_to_leq(a, b, c_target, op)
        if normalized is None:
            return None
        obligations, _is_eq = normalized

        clauses = ClauseStorage()
        for a1, b1, c1, _ in obligations:
            if a1 == -b1:
                left, right = (x, y) if a1 > 0 else (y, x)
                clauses.extend(left._order_implications(right, c1 // abs(a1))._enforcement_rows())
                continue
            xx, aa, yy, bb = x, a1, y, b1
            if (xx.ub - xx.lb) > (yy.ub - yy.lb):
                xx, aa, yy, bb = yy, bb, xx, aa

            # Use nonnegative ladder counts, reversing negative-coefficient inputs.
            bound = c1 - aa * (xx.lb if aa > 0 else xx.ub) - bb * (yy.lb if bb > 0 else yy.ub)
            step_x, step_y = abs(aa), abs(bb)
            width_x, width_y = xx.ub - xx.lb, yy.ub - yy.lb
            for k, limit in affine_leq_cuts(width_x, step_x, width_y, step_y, bound):
                antecedent = _EncoderDispatch._int_cmp_constraint(
                    xx, ">=" if aa > 0 else "<=", xx.lb + k if aa > 0 else xx.ub - k
                )
                consequent = (
                    False
                    if limit < 0
                    else _EncoderDispatch._int_cmp_constraint(
                        yy, "<=" if bb > 0 else ">=", yy.lb + limit if bb > 0 else yy.ub - limit
                    )
                )
                _EncoderDispatch._lit_implies(clauses, model, antecedent, consequent)
        return ClauseGroup._from_dimacs_trusted(model, clauses)

    @staticmethod
    def _try_trivariate_int_fastpath(model: "Model", extracted, op: str) -> ClauseGroup | None:
        """Compile normalized ``x + y <= z`` using direct or merged order thresholds."""
        if op not in ("<=", "<", ">=", ">"):
            return None
        addition = _EncoderDispatch._extract_addition(extracted, op)
        if addition is None:
            return None
        x, y, z, c_target = addition
        coeff_items = [(x, 1), (y, 1), (z, -1)]
        nx = len(x._threshold_lits)
        ny = len(y._threshold_lits)
        delta = c_target - x.lb - y.lb + z.lb
        route = addition_encoding(nx, ny, z.ub - z.lb, delta)
        if route == "general":
            return compile_sum(model, coeff_items, -delta, "<=")
        if route == "direct":
            return _EncoderDispatch._compile_trivariate_int_pairwise_leq(model, x, y, z, c_target)
        return _EncoderDispatch._compile_trivariate_int_merged_leq(model, x, y, z, c_target)

    @staticmethod
    def _compile_trivariate_int_pairwise_leq(
        model: "Model",
        x: IntVar,
        y: IntVar,
        z: IntVar,
        c_target: int,
    ) -> ClauseGroup:
        """Compile ``x + y - z <= c_target`` by pairwise threshold implications."""
        if x.ub - x.lb > y.ub - y.lb:
            x, y = y, x
        nx = x.ub - x.lb
        ny = y.ub - y.lb
        nz = z.ub - z.lb
        # Count upward in x/y and downward from z.ub.
        bound = c_target - x.lb - y.lb + z.ub
        clauses: list[Clause] = []
        for i, remaining in affine_leq_cuts(nx, 1, ny + nz, 1, bound):
            xi = _EncoderDispatch._int_cmp_constraint(x, ">=", x.lb + i)
            for j, limit in affine_leq_cuts(ny, 1, nz, 1, remaining):
                yj = _EncoderDispatch._int_cmp_constraint(y, ">=", y.lb + j)
                zk = (
                    False
                    if limit < 0
                    else _EncoderDispatch._int_cmp_constraint(z, ">=", z.ub - limit)
                )
                _EncoderDispatch._lit_conj_implies(clauses, model, xi, yj, zk)
        return ClauseGroup(model, clauses)

    @staticmethod
    def _compile_trivariate_int_merged_leq(
        model: "Model",
        x: IntVar,
        y: IntVar,
        z: IntVar,
        c_target: int,
    ) -> ClauseGroup:
        """Compile ``x + y - z <= c_target`` via unary merged sum thresholds."""
        nsum = len(x._threshold_lits) + len(y._threshold_lits)
        delta_count = c_target - x.lb - y.lb + z.lb
        lo = max(0, min(nsum, delta_count + 1))
        hi = min(nsum, max(0, delta_count + len(z._threshold_lits) + 1))
        clauses, sum_ge = _EncoderDispatch._build_unary_sum_ge_ladder(
            model,
            x._threshold_lits,
            y._threshold_lits,
            thresholds=range(max(1, lo), hi + 1),
        )
        for r in range(lo, hi + 1):
            sum_ge_r = True if r == 0 else sum_ge[r]
            z_count_ge = r - delta_count
            if z_count_ge <= 0:
                zk: bool | Literal = True
            elif z_count_ge > len(z._threshold_lits):
                zk = False
            else:
                zk = _EncoderDispatch._int_cmp_constraint(z, ">=", z.lb + z_count_ge)
            _EncoderDispatch._lit_implies(clauses, model, sum_ge_r, zk)

        clauses.extend(_EncoderDispatch._addition_domain_cuts(model, x, y, z, c_target))
        return ClauseGroup(model, clauses)

    @staticmethod
    def _try_univariate_with_bool_fastpath(model: "Model", op: str, parts) -> ClauseGroup | None:
        """Compile a one-integer, one-Boolean affine sum."""
        if parts is None:
            return None
        integers, booleans, offset = parts
        if len(integers) != 1 or len(booleans) != 1:
            return None
        ((x, a),) = integers
        ((b_lit, w),) = booleans
        c_target = -offset  # a*x + w*b_lit OP c_target

        clauses: list[Clause] = []
        # Branch 1: b_lit is false => contribution 0
        _EncoderDispatch._emit_univariate_affine_gated(clauses, model, ~b_lit, x, a, op, c_target)
        # Branch 2: b_lit is true => contribution w
        _EncoderDispatch._emit_univariate_affine_gated(
            clauses, model, b_lit, x, a, op, c_target - w
        )
        return ClauseGroup(model, clauses)

    @staticmethod
    def _try_bivariate_with_bool_fastpath(model: "Model", op: str, parts) -> ClauseGroup | None:
        """Compile a two-integer, one-Boolean affine sum."""
        if parts is None:
            return None
        integers, booleans, offset = parts
        if len(integers) != 2 or len(booleans) != 1:
            return None
        (x, a), (y, b) = sorted(integers, key=lambda item: id(item[0]))
        ((bit, w),) = booleans
        c_target = -offset

        g_false = _EncoderDispatch._compile_bivariate_int(model, x, a, y, b, c_target, op)
        if g_false is None:
            return None
        g_true = _EncoderDispatch._compile_bivariate_int(model, x, a, y, b, c_target - w, op)
        if g_true is None:
            return None

        false_rows = list(g_false._enforcement_rows())
        true_rows = list(g_true._enforcement_rows())
        common = set(false_rows).intersection(true_rows)
        gate = model._lit_to_dimacs(bit)

        def rows():
            # Shared clauses hold for either flag value and need no guard.
            for row in false_rows:
                yield row if row in common else (*row, gate)
            for row in true_rows:
                if row not in common:
                    yield (*row, -gate)

        return ClauseGroup._from_dimacs_trusted(model, rows())

    @staticmethod
    def _try_small_integer_fastpath(model, lhs, op, rhs, *, normalized=None):
        """Recognize pure integer operands once, retaining the mixed-Boolean fallback."""
        extracted = _EncoderDispatch._extract_integer_comparison(lhs, rhs)
        if extracted is not None:
            items, target = extracted
            if len(items) == 1:
                ((variable, coefficient),) = items
                clauses = []
                _EncoderDispatch._emit_univariate_affine_gated(
                    clauses,
                    model,
                    True,
                    variable,
                    coefficient,
                    op,
                    target,
                )
                return ClauseGroup(model, clauses)
            minimum = sum(c * (v.lb if c > 0 else v.ub) for v, c in items)
            # Preserve the zero-bound encoding without normalizing every threshold.
            if op in ("<=", "<") and target - (op == "<") == minimum:
                zero = _EncoderDispatch._try_nonnegative_zero_leq_fastpath(
                    model, lhs.expr, op, rhs.expr, normalized=normalized
                )
                if zero is not None:
                    return zero
            if len(items) == 2:
                (x, a), (y, b) = items
                return _EncoderDispatch._compile_bivariate_int(model, x, a, y, b, target, op)
            if len(items) == 3:
                return _EncoderDispatch._try_trivariate_int_fastpath(model, extracted, op)
            return None
        parts = _EncoderDispatch._extract_affine_parts(
            model, lhs.expr - rhs.expr, allow_booleans=True
        )
        result = _EncoderDispatch._try_univariate_with_bool_fastpath(model, op, parts)
        if result is not None:
            return result
        result = _EncoderDispatch._try_nonnegative_zero_leq_fastpath(
            model, lhs.expr, op, rhs.expr, normalized=normalized
        )
        if result is not None:
            return result
        return _EncoderDispatch._try_bivariate_with_bool_fastpath(model, op, parts)

    @staticmethod
    def try_specialized(model, lhs, op, rhs, *, trace=False, normalized=None, shared=False):
        """One priority list shared by eager posting and explicit compilation."""
        lhs, rhs = analyze_affine_side(model, lhs), analyze_affine_side(model, rhs)
        for compiler, label in (
            (
                partial(_EncoderDispatch._try_unary_adder_eq_fastpath, shared=shared),
                "fast_unary_adder_eq",
            ),
            (_EncoderDispatch._try_weighted_sum_eq_fastpath, None),
            (
                partial(_EncoderDispatch._try_int_equals_unit_bool_sum_fastpath, shared=shared),
                "fast_boolsum",
            ),
            (_EncoderDispatch._try_boolsum_bigm_fastpath, "fast_boolsum_bigm"),
            (
                partial(_EncoderDispatch._try_mixed_int_boolsum_bigm_fastpath, shared=shared),
                "fast_mixed_bigm",
            ),
            (_EncoderDispatch._try_integer_sum_bigm_fastpath, None),
            (
                partial(_EncoderDispatch._try_small_integer_fastpath, normalized=normalized),
                "fast_integer",
            ),
        ):
            group = compiler(model, lhs, op, rhs)
            if group is not None:
                if trace and label is not None:
                    model._debug(
                        model.DEBUG_COMPILE,
                        f"encode path={label} op={op} clauses={len(group._enforcement_rows())}",
                    )
                return group
        return None

    @staticmethod
    def compile(model: "Model", lhs: PBExpr, op: str, rhs: PBExpr) -> ClauseGroup:
        """Compatibility entry for internal specialized encoders."""
        lhs = model._lower_hard_pb(lhs)
        rhs = model._lower_hard_pb(rhs)
        return _EncoderDispatch.compile_lowered(model, lhs, op, rhs)

    @staticmethod
    def compile_affine_sum(model, affine, op):
        if affine is not None:
            items = affine.items
            if len(items) >= 2 and any(x.ub - x.lb > 1 for x, _ in items):
                constant = affine.constant
                cmp_op, sum_bound = _EncoderDispatch._bound_from_zero_compare(op, constant)
                scale = abs(items[0][1])
                if not affine.overlapping and all(abs(c) == scale for _, c in items):
                    return compile_sum(model, items, -sum_bound, cmp_op)
                return compile_weighted_sum(model, items, sum_bound, cmp_op)

        return None

    @staticmethod
    def compile_lowered(
        model, lhs, op, rhs, *, normalized=None, specialized_checked=False, conditions=()
    ):
        return _EncoderDispatch._compile_lowered(
            model,
            lhs,
            op,
            rhs,
            normalized=normalized,
            specialized_checked=specialized_checked,
            conditions=conditions,
        )

    @staticmethod
    def compile_template(model, lhs, op, rhs, *, normalized=None, specialized_checked=False):
        result = _EncoderDispatch._compile_lowered(
            model,
            lhs,
            op,
            rhs,
            normalized=normalized,
            specialized_checked=specialized_checked,
            track_enforcement=True,
        )
        if isinstance(result, CompiledConstraint):
            return result
        return CompiledConstraint.from_group(result)

    @staticmethod
    def _compile_lowered(
        model,
        lhs,
        op,
        rhs,
        *,
        normalized=None,
        specialized_checked=False,
        conditions=(),
        track_enforcement=False,
    ):
        def guarded(group):
            for condition in conditions:
                group = group.only_if(condition)
            return group

        if uses_binary_integer(model, lhs, rhs):
            return guarded(compile_binary_integer_pb(model, lhs, op, rhs, normalized=normalized))
        if not specialized_checked:
            specialized = _EncoderDispatch.try_specialized(
                model, lhs, op, rhs, trace=True, normalized=normalized
            )
            if specialized is not None:
                return guarded(specialized)

        # Existing small-arity and mixed Boolean fast paths keep precedence.
        difference = lhs - rhs
        affine = _EncoderDispatch._extract_integer_sum_with_bools(model, difference)
        group = _EncoderDispatch.compile_affine_sum(model, affine, op)
        if group is not None:
            return guarded(group)

        if normalized is None:
            normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
        cmp_op = normalized.comparator
        reduced = normalized.reduced
        if reduced.truth is not None:
            return guarded(
                ClauseGroup(
                    model, [Clause(model, [model._get_bool_constant_literal(reduced.truth)])]
                )
            )
        weights, bound = reduced.weights, reduced.bound

        # Cardinality fast path: all coefficients are unit.
        if all(w == 1 for w in weights):
            model._debug(
                model.DEBUG_COMPILE,
                f"encode path=structured_card_auto op={cmp_op} bound={bound} n={len(normalized.literals)}",
            )
        else:
            model._debug(
                model.DEBUG_COMPILE,
                f"encode path=structured_pb_auto op={cmp_op} bound={bound} n={len(normalized.literals)} weights_sum={reduced.total}",
            )

        oriented, weights, comparator, bound = normalized.for_batch()
        lits = [model._lit_to_dimacs(lit) for lit in oriented]
        if comparator == "<=":
            if track_enforcement:
                return model._compiled_pb_from_encoding(
                    _ModelPBCompiler._compile_prepared(
                        lits,
                        list(weights),
                        bound,
                        "<=",
                        model._structure_facts,
                        model._top_id(),
                        track_enforcement=True,
                    )
                )
            return _EncoderDispatch._compile_structured_auto_leq(
                model,
                lits,
                weights,
                bound,
                **({"conditions": conditions} if conditions else {}),
            )
        elif comparator == "==":
            return guarded(
                _EncoderDispatch._compile_structured_auto_eq(model, lits, weights, bound)
            )
        else:
            raise ValueError(f"Unsupported PB op {cmp_op!r}")

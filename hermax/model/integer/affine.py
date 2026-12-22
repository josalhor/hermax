from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING
from .thresholds import ThresholdLiterals
from ..compilation.presolve.kernels import combine_owned
from ..variables import IntVar

if TYPE_CHECKING:
    from ..core import Model
    from ..expressions import PBExpr, Literal
    from ..variables import IntVar


@dataclass(slots=True)
class IntegerSum:
    items: list[tuple["IntVar", int]]
    constant: int
    overlapping: bool


def _positive_boolean_coefficients(booleans, offset):
    """Combine signed literal contributions as coefficients of positive IDs."""
    terms: dict[int, tuple["Literal", int]] = {}
    constant = offset
    for literal, coefficient in booleans:
        if not isinstance(coefficient, int):
            return None
        if not literal.polarity:
            constant += coefficient
            literal, coefficient = ~literal, -coefficient
        previous = terms.get(literal.id)
        total = coefficient + (previous[1] if previous else 0)
        if total:
            terms[literal.id] = literal, total
        else:
            terms.pop(literal.id, None)

    return terms, constant


def extract_integer_sum(model: "Model", expr: "PBExpr") -> IntegerSum | None:
    """Recover integer counts and residual literals from a flattened PB sum."""
    if expr.int_terms:
        raise RuntimeError("Integer affine extraction requires lowered integer terms.")
    positive = _positive_boolean_coefficients(
        ((term.literal, term.coefficient) for term in expr.terms),
        expr.constant,
    )
    if positive is None:
        return None
    terms, constant = positive

    owners: dict[int, tuple["IntVar", list[int]]] = {}
    for literal, coefficient in terms.values():
        info = model._intvar_threshold_owner_by_litid.get(literal.id)
        if info is not None:
            owner, _ = info
            owners.setdefault(id(owner), (owner, []))[1].append(coefficient)

    items: list[tuple["IntVar", int]] = []
    overlapping = False
    for owner, coefficients in owners.values():
        width = owner.ub - owner.lb
        bits = owner._threshold_lits
        # A complete uniform ladder has no residual coefficients. Remove
        # its known reserved IDs without walking the literal wrappers again.
        if (
            isinstance(bits, ThresholdLiterals)
            and len(bits) == width == len(coefficients)
            and coefficients.count(coefficients[0]) == width
        ):
            items.append((owner, coefficients[0]))
            for lit_id in range(bits.start, bits.start + width):
                del terms[lit_id]
            continue
        frequencies = Counter(coefficients)
        frequencies[0] += width - len(coefficients)
        base, count = max(frequencies.items(), key=lambda pair: pair[1])
        # A strict majority identifies one background coefficient without
        # inventing an integer contribution for sparse threshold predicates.
        if not base or count * 2 <= width:
            continue
        items.append((owner, base))
        for literal in owner._threshold_lits:
            previous = terms.get(literal.id)
            residual = (previous[1] if previous else 0) - base
            if residual:
                terms[literal.id] = literal, residual
                overlapping = True
            else:
                terms.pop(literal.id, None)

    if not items:
        return None
    items.extend((model.as_int(literal), coefficient) for literal, coefficient in terms.values())
    return IntegerSum(items, constant, overlapping)


def _semantic_affine_side(expr):
    """Full-order operands and independent Boolean terms.

    Reject raw order cuts, one-bit views and binary representations.
    Combine repeated full-order owners before lowering.
    Offsets share a full threshold range and are folded into the constant.
    """
    if expr.int_terms and not expr._collapsed:
        return None
    for term in expr.terms:
        if not isinstance(term.coefficient, int):
            return None
        if not term.coefficient:
            continue
        model = term.literal._model
        if (
            term.literal.id in model._intvar_threshold_owner_by_litid
            or term.literal.id in model._binary_int_bits
        ):
            return None
    offset = expr.constant
    items = []
    for coefficient, variable in expr.int_terms:
        if (
            not isinstance(variable, IntVar)
            or getattr(variable, "_ready", True) is False
            or variable.encoding != "order"
        ):
            return None
        if variable.lb == variable.ub:
            offset += coefficient * variable.lb
            continue
        # Public compressed owners and symbolic offset views are normalized
        # by PB intake / physical lowering, not by inspecting their bits here.
        if variable._compact_owner is not None or variable._offset_source is not None:
            return None
        if variable._encoding_pending:
            # A pending full-order declaration has exactly the same shape as
            # its future ladder. Classification must not choose that encoding.
            if variable._is_view or variable.ub - variable.lb < 2:
                return None
            owner = variable
        else:
            bits = variable._stored_threshold_lits
            if not isinstance(bits, ThresholdLiterals) or len(bits) < 2:
                return None
            owner = variable._encoding_owner()
            if owner._encoding_pending or owner._stored_threshold_lits is not bits:
                return None
        items.append((owner, coefficient))
        offset += coefficient * (variable.lb - owner.lb)
    integers = combine_owned(items)
    # The specialized Boolean-only routes consume ordinary Boolean PBExprs.
    # Retain their exact behavior for a canceled integer side by lowering.
    if expr.int_terms and any(t.coefficient for t in expr.terms) and not integers:
        return None
    return integers, offset


@dataclass(slots=True)
class AffineComparison:
    items: list[tuple[IntVar, int]]
    booleans: list[tuple["Literal", int]]
    target: int

    def count_sum(self, model):
        terms, constant = _positive_boolean_coefficients(
            self.booleans,
            sum(c * x.lb for x, c in self.items) - self.target,
        )
        return IntegerSum(
            self.items + [(model.as_int(lit), c) for lit, c in terms.values()],
            constant,
            False,
        )


def semantic_affine_pair(lhs, rhs):
    if not (lhs.int_terms or rhs.int_terms):
        return None
    left, right = _semantic_affine_side(lhs), _semantic_affine_side(rhs)
    if left is None or right is None:
        return None
    items = combine_owned(
        (owner, sign * c) for (side, _), sign in ((left, 1), (right, -1)) for owner, c in side
    )
    if not items:
        return None  # Preserve legacy constant-only route and sentinel.
    diff = lhs - rhs if lhs.terms or rhs.terms else None
    booleans = [(term.literal, term.coefficient) for term in diff.terms] if diff is not None else []
    return AffineComparison(items, booleans, right[1] - left[1])


@dataclass(slots=True)
class AffineSide:
    """One operand's shape, retaining raw Boolean multiplicity.

    Complete order ladders, Boolean counts and single weighted flags are
    distinct projections. A sparse/negative threshold can invalidate the
    affine projection without invalidating the Boolean count projection.
    """

    expr: "PBExpr"
    integers: list | None
    booleans: list
    offset: int
    count: tuple | None
    singleton: tuple | None

    def parts(self, *, allow_booleans, unit_booleans=False):
        if self.integers is None or (self.booleans and not allow_booleans):
            return None
        booleans = self.booleans
        if unit_booleans:
            if any(c != 1 for _, c in booleans):
                return None
        elif not self.expr.int_terms:
            booleans = combine_owned(booleans, key=lambda lit: (lit.id, lit.polarity))
        return self.integers, booleans, self.offset

    def pure(self):
        if self.integers is None or self.booleans:
            return None
        return self.integers, self.offset

    def integer_and_units(self):
        parts = self.parts(allow_booleans=True, unit_booleans=True)
        if parts is None or len(parts[0]) != 1:
            return None
        ((x, a),) = parts[0]
        return x, a, [lit for lit, _ in parts[1]], parts[2]


def analyze_affine_side(model, expr):
    """Classify a side once, without allocating or realizing integer views."""
    if expr.int_terms:
        direct = _semantic_affine_side(expr)
        if direct is None:
            return AffineSide(expr, None, [], 0, None, None)
        integers, offset = direct
        booleans = [(t.literal, t.coefficient) for t in expr.terms if t.coefficient]
        count = ([], offset) if not integers and not booleans else None
        return AffineSide(expr, integers, booleans, offset, count, None)

    owners = {}
    booleans = []
    units = []
    count_valid = True
    affine_valid = True
    nonzero = 0
    singleton = None
    for term in expr.terms:
        coefficient = int(term.coefficient)
        literal = term.literal
        info = model._intvar_threshold_owner_by_litid.get(literal.id)
        if count_valid:
            if coefficient != 1 or (info is not None and info[0].ub - info[0].lb > 1):
                count_valid = False
            else:
                units.append(literal)
        if not coefficient:
            continue
        nonzero += 1
        if info is None:
            booleans.append((literal, coefficient))
            if nonzero == 1:
                singleton = literal, coefficient, int(expr.constant)
            continue
        if not literal.polarity:
            affine_valid = False
            continue
        owner, index = info
        _, previous, seen = owners.setdefault(id(owner), (owner, coefficient, set()))
        if previous != coefficient or index in seen:
            affine_valid = False
        seen.add(index)
    integers = []
    offset = int(expr.constant)
    if affine_valid:
        for owner, coefficient, seen in owners.values():
            if len(seen) != len(owner._threshold_lits):
                affine_valid = False
                break
            integers.append((owner, coefficient))
            offset -= coefficient * owner.lb
    return AffineSide(
        expr,
        integers if affine_valid else None,
        booleans,
        offset,
        (units, int(expr.constant)) if count_valid else None,
        singleton if nonzero == 1 else None,
    )


def extract_affine_parts(model, expr, *, allow_booleans, unit_booleans=False):
    """Compatibility projection of the common operand analysis."""
    return analyze_affine_side(model, expr).parts(
        allow_booleans=allow_booleans,
        unit_booleans=unit_booleans,
    )

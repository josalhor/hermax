"""Canonicalization primitives shared by PB modelling and encoding layers.

The structured PB encoders require strictly positive coefficients.  This
module owns the semantic rewrite that makes a signed Boolean sum canonical:
``-w * literal == w * ~literal - w``.
"""

from dataclasses import dataclass
from math import gcd
from typing import Callable, Generic, Hashable, Iterable, TypeVar


_Literal = TypeVar("_Literal")


@dataclass(frozen=True)
class NormalizedPBTerms(Generic[_Literal]):
    """A positive-coefficient Boolean sum plus its constant offset."""

    terms: tuple[tuple[int, _Literal], ...]
    constant: int


def normalize_signed_terms(
    terms: Iterable[tuple[int | float, _Literal]],
    constant: int,
    *,
    flip: Callable[[_Literal], _Literal],
    key: Callable[[_Literal], Hashable] | None = None,
) -> NormalizedPBTerms[_Literal]:
    """Return an equivalent sum with strictly positive coefficients.

    The input represents ``constant + sum(weight * literal)``.  Negative
    terms are rewritten by complementing their literal and adjusting the
    constant.  Terms that become identical are coalesced in first-seen order.

    ``flip`` and ``key`` make the operation independent of the literal
    representation, so it works for both model literals and DIMACS integers.
    """
    if isinstance(constant, bool) or not isinstance(constant, int):
        raise ValueError("PB constant must be an integer.")

    literal_key = key or (lambda literal: literal)  # type: ignore[return-value]
    coefficients: dict[Hashable, int] = {}
    literals: dict[Hashable, _Literal] = {}
    order: list[Hashable] = []
    normalized_constant = int(constant)

    for weight, literal in terms:
        if isinstance(weight, bool) or not isinstance(weight, int):
            raise ValueError("PB integer coefficients must be integers.")
        coefficient = int(weight)
        if coefficient == 0:
            continue
        if coefficient < 0:
            literal = flip(literal)
            coefficient = -coefficient
            normalized_constant -= coefficient
        literal_id = literal_key(literal)
        if literal_id not in coefficients:
            coefficients[literal_id] = 0
            literals[literal_id] = literal
            order.append(literal_id)
        coefficients[literal_id] += coefficient

    return NormalizedPBTerms(
        terms=tuple(
            (coefficients[literal_id], literals[literal_id])
            for literal_id in order
            if coefficients[literal_id] > 0
        ),
        constant=normalized_constant,
    )

@dataclass(frozen=True, slots=True)
class ReducedPBBound:
    """GCD-scaled positive sum bound; truth is None unless trivial."""

    weights: tuple[int, ...]
    comparator: str
    bound: int
    total: int
    truth: bool | None


def reduce_positive_bound(weights, comparator: str, bound: int, *, multiplicities=None) -> ReducedPBBound:
    """Normalize arithmetic once, independent of representation and emission.

    Input coefficients must already be positive integers. An equality off
    the coefficient lattice is false, never a rounded equality.
    Multiplicities describe repeated weights without expanding them.
    Returned weights remain one per input group; total counts every occurrence.
    """
    weights = tuple(weights)
    divisor = gcd(*weights) if weights else 1
    incompatible = comparator == "==" and bound % divisor != 0
    if divisor > 1:
        weights = tuple(w // divisor for w in weights)
        bound = -((-bound) // divisor) if comparator == ">=" else bound // divisor
    if multiplicities is None:
        total = sum(weights)
    else:
        multiplicities = tuple(multiplicities)
        if len(multiplicities) != len(weights):
            raise ValueError("Coefficient and multiplicity counts differ.")
        total = sum(w*n for w,n in zip(weights, multiplicities))
    if incompatible:
        truth = False
    elif comparator == "<=":
        truth = False if bound < 0 else True if bound >= total else None
    elif comparator == ">=":
        truth = True if bound <= 0 else False if bound > total else None
    elif comparator == "==":
        truth = False if not 0 <= bound <= total else True if not weights else None
    else:
        raise ValueError(f"Unsupported PB comparator {comparator!r}")
    return ReducedPBBound(weights, comparator, bound, total, truth)

@dataclass(frozen=True, slots=True)
class ReducedCountBound:
    """A signed rank sum and its equivalent positive-oriented bound.

    Each rank ranges from zero to its width. Negative coefficients are
    represented by reversed ranks, without constructing threshold literals.
    """
    coefficients: tuple[int, ...]
    bound: int
    positive: ReducedPBBound

    def oriented(self, comparator: str) -> tuple[tuple[int, ...], int]:
        if comparator == ">=":
            return tuple(-c for c in self.coefficients), self.positive.total - self.positive.bound
        return self.coefficients, self.positive.bound


def reduce_count_bound(widths, coefficients, comparator, bound) -> ReducedCountBound:
    """Reuse the PB lattice reduction, with a multiplicity per rank."""
    coefficients = tuple(coefficients)
    widths = tuple(widths)
    if len(widths) != len(coefficients) or any(c == 0 for c in coefficients):
        raise ValueError("Expected one nonzero coefficient per rank.")
    lower = sum(min(0, c) * w for c, w in zip(coefficients, widths))
    positive = reduce_positive_bound(
        (abs(c) for c in coefficients), comparator, bound - lower, multiplicities=widths,
    )
    signed = tuple(-w if c < 0 else w for c, w in zip(coefficients, positive.weights))
    divisor = abs(coefficients[0]) // positive.weights[0] if coefficients else 1
    return ReducedCountBound(signed, positive.bound + lower // divisor, positive)

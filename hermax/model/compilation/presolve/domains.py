"""Exact finite integer domains and arithmetic progression restrictions.

Domain is the compiler-facing interval/explicit-set representation. Lattice
is the compact analysis representation; converting a large progression to a
Domain deliberately returns its hull. All restrictions share one intersection
kernel and never discard holes accidentally.
"""
from dataclasses import dataclass
from math import gcd

from .kernels import align_interval, linear_congruence


def _restrict(lo, hi, values, lower=None, upper=None, support=None,
              *, period=1, residue=0):
    """Intersect a bounded set with a hull, optional support and progression.

    Values, if present, are sorted unique. Never enumerate an interval.
    Return (first, last, explicit support) or None.
    """
    lower = lo if lower is None else max(lo, lower)
    upper = hi if upper is None else min(hi, upper)
    if period != 1:
        lower, upper = align_interval(lower, upper, period, residue)
    if lower > upper:
        return None
    if support is not None:
        old = None if values is None else set(values)
        values = tuple(sorted({v for v in support
                               if lower <= v <= upper
                               and (v-residue) % period == 0
                               and (old is None or v in old)}))
    elif values is not None:
        values = tuple(v for v in values if lower <= v <= upper
                       and (v-residue) % period == 0)
    if values is not None:
        if not values:
            return None
        lower, upper = values[0], values[-1]
    return lower, upper, values


@dataclass(frozen=True, slots=True)
class Domain:
    lo: int
    hi: int
    vals: tuple | None = None

    @staticmethod
    def finite(values):
        a = tuple(sorted(set(values)))
        if not a:
            raise ValueError("empty domain")
        return Domain(a[0], a[-1], a)

    @property
    def size(self):
        return self.hi - self.lo + 1 if self.vals is None else len(self.vals)

    def small(self, cap):
        return (
            self.vals
            if self.vals is not None and len(self.vals) <= cap
            else (
                tuple(range(self.lo, self.hi + 1))
                if self.vals is None and self.size <= cap
                else None
            )
        )

    def contains(self, x):
        return self.lo <= x <= self.hi and (self.vals is None or x in self.vals)

    def intersect(self, lo=None, hi=None, vals=None):
        """Return the exact restriction, self if unchanged, or None if empty.

        Existing holes cannot be lost. Explicit values are intersected, not
        installed as a replacement domain.
        """
        if vals is None and (lo is None or lo <= self.lo) and (hi is None or hi >= self.hi):
            return self
        restricted = _restrict(self.lo, self.hi, self.vals, lo, hi, vals)
        if restricted is None:
            return None
        lower, upper, vals = restricted
        if vals is not None and self.vals is None and len(vals) == upper - lower + 1:
            vals = None
        result = Domain(lower, upper, vals)
        return self if result == self else result


@dataclass(frozen=True, slots=True)
class Lattice:
    lo: int
    hi: int
    step: int = 1
    residue: int = 0
    vals: tuple | None = None

    @property
    def size(self):
        return (self.hi - self.lo) // self.step + 1 if self.vals is None else len(self.vals)

    def contains(self, v):
        return (
            self.lo <= v <= self.hi
            and (v - self.residue) % self.step == 0
            and (self.vals is None or v in self.vals)
        )

    @staticmethod
    def from_domain(d):
        s = 1
        if d.vals and len(d.vals) > 1:
            s = 0
            for v in d.vals:
                s = gcd(s, v - d.lo)
                if s == 1:
                    break
        return Lattice(d.lo, d.hi, s, d.lo % s, d.vals)

    def intersect(self, step, residue, lo=None, hi=None, *, vals=None):
        a, b = self.step, step
        if b > 0 and a % b == 0:
            if (residue - self.residue) % b:
                return None
            m = a
            r = self.residue % a
            if (
                self.vals is None and vals is None
                and (lo is None or lo <= self.lo)
                and (hi is None or hi >= self.hi)
                and r == self.residue
                and self.lo % a == r
                and self.hi % a == r
                and (self.lo != self.hi or a == 1)
            ):
                return self
        else:
            solution = linear_congruence(a, residue - self.residue, b)
            if solution is None:
                return None
            q, k = solution
            m = a * q
            r = (self.residue + a * k) % m
        restricted = _restrict(self.lo, self.hi, self.vals, lo, hi, vals,
                               period=m, residue=r)
        if restricted is None:
            return None
        lower, upper, vs = restricted
        if lower == upper:
            return Lattice(lower, upper, 1, 0, vs)
        if vals is not None and vs is not None:
            # Explicit support may imply a stronger progression, but never
            # weaken the already certified restriction.
            return Lattice.from_domain(Domain(lower, upper, vs))
        return Lattice(lower, upper, m, r, vs)

    def small_domain(self, cap=256):
        if self.vals is not None:
            return Domain.finite(self.vals)
        if self.step == 1 or self.size > cap:
            return Domain(self.lo, self.hi)
        return Domain.finite(range(self.lo, self.hi + 1, self.step))


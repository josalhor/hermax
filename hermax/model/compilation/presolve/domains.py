"""Exact bounded integer sets: interval, progression, or explicit support."""
from dataclasses import dataclass
from math import gcd

from .kernels import align_interval, linear_congruence, isolate, covers_bounds


@dataclass(frozen=True, slots=True)
class Domain:
    lo: int
    hi: int
    vals: tuple | None = None
    step: int = 1  # aligned endpoints; residue is implicit in lo

    @staticmethod
    def finite(values):
        a = tuple(sorted(set(values)))
        if not a:
            raise ValueError("empty domain")
        return Domain(a[0], a[-1], a)

    @property
    def residue(self):
        return self.lo % self.step

    @property
    def size(self):
        return (self.hi - self.lo) // self.step + 1 if self.vals is None else len(self.vals)

    def small(self, cap):
        if self.size > cap:
            return None
        return self.vals if self.vals is not None else tuple(range(self.lo, self.hi + 1, self.step))

    def contains(self, x):
        return (self.lo <= x <= self.hi and (self.step == 1 or (x - self.lo) % self.step == 0)
                and (self.vals is None or x in self.vals))

    def progression(self):
        """Canonical congruence of an explicit support, without losing holes."""
        if self.vals is None:
            return self
        step = 0
        for v in self.vals:
            step = gcd(step, v - self.lo)
            if step == 1:
                break
        step = step or 1
        return self if step == self.step else Domain(self.lo, self.hi, self.vals, step)

    def intersect(self, lo=None, hi=None, vals=None, *, step=1, residue=0):
        """Intersect with a hull, optional finite support and congruence."""
        m = self.step
        if m % step == 0:
            if (self.lo - residue) % step:
                return None
            if vals is None and (lo is None or lo <= self.lo) and (hi is None or hi >= self.hi):
                return self
            r = self.lo % m
        else:
            solution = linear_congruence(m, residue - self.lo, step)
            if solution is None:
                return None
            q, k = solution
            r = self.lo + m * k
            m *= q
        lo = self.lo if lo is None else max(self.lo, lo)
        hi = self.hi if hi is None else min(self.hi, hi)
        if m != 1:
            lo, hi = align_interval(lo, hi, m, r)
        if lo > hi:
            return None
        old = self.vals
        if vals is not None:
            allowed = None if old is None else set(old)
            vals = tuple(sorted({v for v in vals if lo <= v <= hi
                                 and (v-lo) % m == 0 and (allowed is None or v in allowed)}))
        elif old is not None:
            vals = tuple(v for v in old if lo <= v <= hi and (v-lo) % m == 0)
        if vals is not None:
            if not vals:
                return None
            lo, hi = vals[0], vals[-1]
            if old is None and len(vals) == (hi-lo)//m + 1:
                vals = None
        result = Domain(lo, hi, vals, m if lo != hi else 1)
        return self if result == self else result

    def preimage(self, a, b, lo, hi):
        if not a:
            return self if covers_bounds(b, b, lo, hi) else None
        return self.intersect(*isolate(a, None if lo is None else lo-b,
                                      None if hi is None else hi-b))

    def small_domain(self, cap=256):
        """Compiler-facing view. Large progressions retain only their hull."""
        if self.step == 1:
            return self
        if self.vals is not None:
            return Domain(self.lo, self.hi, self.vals)
        return Domain.finite(self.small(cap)) if self.size <= cap else Domain(self.lo, self.hi)

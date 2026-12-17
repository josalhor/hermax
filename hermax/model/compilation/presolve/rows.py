"""Canonical integer rows and exact intersection of their bounds."""

from dataclasses import dataclass
from math import gcd

from .kernels import coeff, ceildiv, intersect_bounds


@dataclass(frozen=True, slots=True)
class Row:
    a: tuple
    lo: int | None = None
    hi: int | None = None

    @staticmethod
    def make(a, lo=None, hi=None):
        return Row._ordered(coeff(a), lo, hi)

    @staticmethod
    def _ordered(a, lo, hi, g=None):
        if a:
            if g is None:
                g = gcd(*(v for _, v in a))
            if g != 1:
                a = tuple(((i, v // g) for i, v in a))
                lo = None if lo is None else ceildiv(lo, g)
                hi = None if hi is None else hi // g
            if a[0][1] < 0:
                a = tuple(((i, -v) for i, v in a))
                lo, hi = (None if hi is None else -hi, None if lo is None else -lo)
        return Row(a, lo, hi)

    @property
    def eq(self):
        return self.lo is not None and self.lo == self.hi

    @property
    def impossible(self):
        return self.lo is not None and self.hi is not None and self.lo > self.hi

    def remap(self, ids):
        """Rename columns through an order-preserving bijection."""
        return Row(tuple((ids[i], a) for i, a in self.a), self.lo, self.hi)

    def holds(self, values):
        s = sum(a * values[i] for i, a in self.a)
        return (self.lo is None or s >= self.lo) and (self.hi is None or s <= self.hi)


def merge_row(old, row):
    """Intersect the ranges of two rows with the same canonical support."""
    if old is None:
        return row
    lo, hi = intersect_bounds(old.lo, old.hi, row.lo, row.hi)
    if (lo, hi) == (old.lo, old.hi):
        return old
    if (lo, hi) == (row.lo, row.hi):
        return row
    return Row(row.a, lo, hi)


def range_bounds(ranges, form, *others):
    row = ranges.get(form)
    lo, hi = (None, None) if row is None else (row.lo, row.hi)
    for index in others:
        lo, hi = intersect_bounds(lo, hi, *range_bounds(index, form))
    return lo, hi


def record_row(ranges, row):
    old = ranges.get(row.a)
    new = merge_row(old, row)
    if new is old or (new.lo is None and new.hi is None):
        return False
    ranges[row.a] = new
    return True

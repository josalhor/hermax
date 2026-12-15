"""Bounded integer lattice inference. No numerical-span expansion.
Progressions are restrictions; original hard equalities stay enforced until a
certified rewrite. Optional small prime field elimination complements row GCD.
"""

from dataclasses import dataclass
from math import gcd
from collections import Counter
from .engine import Domain, ceildiv, Exhausted
from ._fast import other_gcds


@dataclass(frozen=True)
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

    def intersect(self, step, residue, lo=None, hi=None):
        a, b = self.step, step
        if b > 0 and a % b == 0:
            if (residue - self.residue) % b:
                return None
            m = a
            r = self.residue % a
            if (
                self.vals is None
                and (lo is None or lo <= self.lo)
                and (hi is None or hi >= self.hi)
                and r == self.residue
                and self.lo % a == r
                and self.hi % a == r
                and (self.lo != self.hi or a == 1)
            ):
                return self
        else:
            g = gcd(a, b)
            if (residue - self.residue) % g:
                return None
            q = b // g
            k = 0 if q == 1 else ((residue - self.residue) // g) * pow(a // g, -1, q) % q
            m = a * q
            r = (self.residue + a * k) % m
        lower = max(self.lo, self.lo if lo is None else lo)
        upper = min(self.hi, self.hi if hi is None else hi)
        lower += (r - lower) % m
        upper -= (upper - r) % m
        if lower > upper:
            return None
        vs = (
            None
            if self.vals is None
            else tuple(v for v in self.vals if lower <= v <= upper and (v - r) % m == 0)
        )
        if vs is not None:
            if not vs:
                return None
            lower, upper = vs[0], vs[-1]
        if lower == upper:
            return Lattice(lower, upper, 1, 0, vs)
        return Lattice(lower, upper, m, r, vs)

    def small_domain(self, cap=256):
        if self.vals is not None:
            return Domain.finite(self.vals)
        if self.step == 1 or self.size > cap:
            return Domain(self.lo, self.hi)
        return Domain.finite(range(self.lo, self.hi + 1, self.step))


@dataclass(frozen=True)
class LatticeResult:
    domains: tuple
    conflict: bool
    stats: dict


class LatticeEngine:
    def __init__(
        self, domains, rows, *, work=500_000, rounds=6, bits=256, primes=(2, 3, 5, 7), fill=64
    ):
        if any(p not in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31) for p in primes):
            raise ValueError("unsupported prime")
        self.d = [x if isinstance(x, Lattice) else Lattice.from_domain(x) for x in domains]
        self.rows = tuple(rows)
        self.limit = work
        self.work = 0
        self.rounds = rounds
        self.bits = bits
        self.primes = primes
        self.fill = fill
        self.conflict = False
        self.stats = Counter()
        self.changed = False

    def tick(self, n=1):
        if self.work + n > self.limit:
            raise Exhausted
        self.work += n

    def tighten(self, i, m, r, lo=None, hi=None):
        d = self.d[i]
        if (d.step * m).bit_length() > self.bits:
            return
        self.tick(1 + (0 if d.vals is None else len(d.vals)))
        q = d.intersect(m, r, lo, hi)
        if q is None:
            self.conflict = True
            return
        if q != d:
            self.d[i] = q
            self.changed = True
            self.stats["values_removed"] += d.size - q.size
            self.stats["lattice_updates"] += 1

    def row(self, r):
        self.tick(4 * len(r.a) + 1)
        terms = []
        c = 0
        mn = mx = 0
        for i, a in r.a:
            d = self.d[i]
            # use current minimum as origin, not canonical residue; coordinate z>=0
            c += a * d.lo
            if d.lo != d.hi:
                b = a * d.step
                z = (d.hi - d.lo) // d.step
                terms.append((i, a, b, d.lo, d.step, z))
                if b > 0:
                    mx += b * z
                else:
                    mn += b * z
        L = None if r.lo is None else r.lo - c
        U = None if r.hi is None else r.hi - c
        if (L is not None and mx < L) or (U is not None and mn > U):
            self.conflict = True
            return
        eq = r.eq
        g = 0
        if L is not None and U is not None:
            for _, _, b, _, _, _ in terms:
                g = gcd(g, b)
                if g == 1:
                    break
        if L is not None and U is not None and g and ceildiv(L, g) > U // g:
            self.conflict = True
            return
        # GCDs depend on the original activity snapshot, not on tightened
        # domains. Keep the same interleaving of interval and modular updates.
        congruences = iter(other_gcds(terms, 2)) if eq else iter(())
        next_mod = next(congruences, None)
        for k, (i, a, b, o, m, z) in enumerate(terms):
            extent = b * z
            vmin, vmax = (0, extent) if b > 0 else (extent, 0)
            lower = None if L is None else L - (mx - vmax)
            upper = None if U is None else U - (mn - vmin)
            zl, zh = (
                (
                    None if lower is None else ceildiv(lower, b),
                    None if upper is None else upper // b,
                )
                if b > 0
                else (
                    None if upper is None else ceildiv(upper, b),
                    None if lower is None else lower // b,
                )
            )
            lo = None if zl is None else o + m * zl
            hi = None if zh is None else o + m * zh
            self.tighten(i, m, o, lo, hi)
            if self.conflict:
                return
            if next_mod is not None and k == next_mod[0]:
                g = next_mod[1]
                next_mod = next(congruences, None)
                h = gcd(b, g)
                if L % h:
                    self.conflict = True
                    return
                mod = g // h
                if mod > 1:
                    res = (L // h) * pow(b // h, -1, mod) % mod
                    self.tighten(i, m * mod, o + m * res)
                    if self.conflict:
                        return

    def modular(self, p):
        # Work in original x coordinates. Include known fixed residues as
        # singleton equations. Drop overly dense rows (sound relaxation).
        basis = {}

        def insert(a, b):
            while a:
                self.tick(len(a) + 1)
                i = min(a)
                v = a[i]
                if i not in basis:
                    inv = pow(v, -1, p)
                    basis[i] = ({j: c * inv % p for j, c in a.items()}, b * inv % p)
                    return
                q, c = basis[i]
                self.tick(len(q))
                b = (b - v * c) % p
                for j, u in q.items():
                    t = (a.get(j, 0) - v * u) % p
                    if t:
                        a[j] = t
                    elif j in a:
                        del a[j]
                if len(a) > self.fill:
                    return
            if b % p:
                self.conflict = True

        for i, d in enumerate(self.d):
            self.tick()
            if d.lo == d.hi or d.step % p == 0:
                insert({i: 1}, d.lo % p)
            if self.conflict:
                return
        for r in self.rows:
            self.tick(len(r.a) + 1)
            if not r.eq:
                continue
            a = {i: v % p for i, v in r.a if v % p}
            if len(a) <= self.fill:
                insert(a, r.lo % p)
            if self.conflict:
                return
        # backward substitute singleton pivots (and bounded fill for general rows)
        for i in sorted(basis, reverse=True):
            a, b = basis[i]
            a = dict(a)
            for j, v in list(a.items()):
                if j == i or j not in basis:
                    continue
                v = a.get(j, 0)
                if not v:
                    continue
                q, c = basis[j]
                self.tick(len(q))
                b = (b - v * c) % p
                for k, u in q.items():
                    t = (a.get(k, 0) - v * u) % p
                    if t:
                        a[k] = t
                    elif k in a:
                        del a[k]
                if len(a) > self.fill:
                    break
            else:
                basis[i] = a, b
                if len(a) == 1:
                    self.tighten(i, p, b * pow(a[i], -1, p) % p)
                    self.stats["modular_singletons"] += 1
                    if self.conflict:
                        return

    def run(self):
        try:
            for _ in range(self.rounds):
                self.changed = False
                for r in self.rows:
                    self.row(r)
                    if self.conflict:
                        break
                if self.conflict:
                    break
                for p in self.primes:
                    self.modular(p)
                    if self.conflict:
                        break
                if self.conflict or not self.changed:
                    break
        except Exhausted:
            self.stats["exhausted"] = 1
        return LatticeResult(tuple(self.d), self.conflict, dict(self.stats, work=self.work))

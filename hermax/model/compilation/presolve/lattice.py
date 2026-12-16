"""Bounded integer lattice inference. No numerical-span expansion.
Progressions are restrictions; original hard equalities stay enforced until a
certified rewrite. Optional small prime field elimination complements row GCD.
"""

from dataclasses import dataclass
from math import gcd
from collections import Counter
from .engine import ceildiv, Exhausted
from .domains import Domain, Lattice
from .kernels import isolate, linear_congruence, other_gcds, residual_bounds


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
            lower, upper = residual_bounds(L, U, mn, mx, vmin, vmax)
            zl, zh = isolate(b, lower, upper)
            lo = None if zl is None else o + m * zl
            hi = None if zh is None else o + m * zh
            self.tighten(i, m, o, lo, hi)
            if self.conflict:
                return
            if next_mod is not None and k == next_mod[0]:
                g = next_mod[1]
                next_mod = next(congruences, None)
                solution = linear_congruence(b, L, g)
                if solution is None:
                    self.conflict = True
                    return
                mod, res = solution
                if mod > 1:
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

"""Disjoint-support arithmetic bound queries. No optimization solver.
Greedy row packing is incomplete; each selected row independently proves its
piece of an activity bound. Exact fractions are rounded only at the end.
"""

from collections import defaultdict, Counter
from fractions import Fraction
from .engine import Domain, ceildiv, Exhausted, coeff


class Cover:
    def __init__(self, domains, rows, *, work=200000):
        self.d = list(domains)
        self.rows = tuple(rows)
        self.index = defaultdict(list)
        self.work = 0
        self.limit = work
        self.stats = Counter()
        for j, r in enumerate(self.rows):
            if r.a:
                self.index[r.a[0][0]].append(j)

    def tick(self, n=1):
        if self.work + n > self.limit:
            raise Exhausted
        self.work += n

    def bounds(self, terms):
        a = dict(coeff(terms))
        low = {i: min(c * self.d[i].lo, c * self.d[i].hi) for i, c in a.items()}
        high = {i: max(c * self.d[i].lo, c * self.d[i].hi) for i, c in a.items()}
        lo = sum(low.values())
        hi = sum(high.values())
        ls = []
        hs = []
        try:
            self.tick(len(a) + 1)
            for i, c in a.items():
                for j in self.index.get(i, ()):
                    r = self.rows[j]
                    self.tick(len(r.a) + 1)
                    den = r.a[0][1]
                    if any(a.get(k, 0) * den != c * v for k, v in r.a):
                        continue
                    q = Fraction(c, den)
                    ids = frozenset(k for k, _ in r.a)
                    lower, upper = (r.lo, r.hi) if q > 0 else (r.hi, r.lo)
                    if lower is not None:
                        gain = q * lower - sum(low[k] for k in ids)
                        if gain > 0:
                            ls.append((gain, ids, j))
                    if upper is not None:
                        gain = sum(high[k] for k in ids) - q * upper
                        if gain > 0:
                            hs.append((gain, ids, j))
        except Exhausted:
            self.stats["exhausted"] = 1

        def pack(candidates):
            used = set()
            gain = Fraction(0)
            w = []
            for g, ids, j in sorted(candidates, key=lambda x: (-x[0], x[2])):
                if used.isdisjoint(ids):
                    used.update(ids)
                    gain += g
                    w.append(j)
            return gain, w

        g, lw = pack(ls)
        h, hw = pack(hs)
        self.stats["rows_used"] += len(lw) + len(hw)
        lower = lo + g
        upper = hi - h
        return (
            ceildiv(lower.numerator, lower.denominator),
            upper.numerator // upper.denominator,
            tuple(lw),
            tuple(hw),
        )

    def definitions(self, *, rounds=2, pivot_cap=256):
        # Prioritize the least common columns (often a defined result), not all
        # variables of a giant row. No assumptions about names or objective type.
        freq = Counter(i for r in self.rows for i, _ in r.a)
        updates = 0
        conflict = False
        for _ in range(rounds):
            before = updates
            for r in self.rows:
                if not r.eq:
                    continue
                for i, b in sorted(r.a, key=lambda t: (freq[t[0]], t[0]))[:pivot_cap]:
                    if self.work >= self.limit:
                        return (
                            tuple(self.d),
                            conflict,
                            dict(self.stats, work=self.work, updates=updates),
                        )
                    lower, upper, _, _ = self.bounds([(j, c) for j, c in r.a if j != i])
                    L, H = r.lo - upper, r.lo - lower
                    if lower > upper:
                        return (
                            tuple(self.d),
                            True,
                            dict(self.stats, work=self.work, updates=updates),
                        )
                    lo, hi = (ceildiv(L, b), H // b) if b > 0 else (ceildiv(H, b), L // b)
                    d = self.d[i]
                    lo = max(lo, d.lo)
                    hi = min(hi, d.hi)
                    if lo > hi:
                        return (
                            tuple(self.d),
                            True,
                            dict(self.stats, work=self.work, updates=updates),
                        )
                    if d.vals is not None:
                        vals = tuple(v for v in d.vals if lo <= v <= hi)
                        if not vals:
                            return (
                                tuple(self.d),
                                True,
                                dict(self.stats, work=self.work, updates=updates),
                            )
                        q = Domain.finite(vals)
                    else:
                        q = Domain(lo, hi)
                    if q != d:
                        self.d[i] = q
                        updates += 1
            if before == updates:
                break
        return tuple(self.d), conflict, dict(self.stats, work=self.work, updates=updates)

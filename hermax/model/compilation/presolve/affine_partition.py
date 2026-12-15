"""Symbolic affine partition propagation, no span enumeration.
Each exactly-one case has y=a*x+b for integer a,b, plus optional affine rows.
Maintain a hull of possible x for each case. Non-affine cases are skipped,
not approximated by a restrictive relation. Supports are certified relaxations.
"""

from dataclasses import dataclass
from collections import defaultdict
from .engine import Domain, ceildiv
from .partition import PartitionEngine


@dataclass(frozen=True)
class Segment:
    case: int
    a: int
    b: int
    lo: int
    hi: int

    def bounds(self, c, d):
        k = c + d * self.a
        b = d * self.b
        lower = k * self.lo + b
        upper = k * self.hi + b
        return (lower, upper) if k >= 0 else (upper, lower)

    def restrict(self, c, d, L, U):
        k = c + d * self.a
        b = d * self.b
        if k == 0:
            return self if (L is None or b >= L) and (U is None or b <= U) else None
        if k > 0:
            lower = None if L is None else ceildiv(L - b, k)
            upper = None if U is None else (U - b) // k
        else:
            lower = None if U is None else ceildiv(U - b, k)
            upper = None if L is None else (L - b) // k
        lower = self.lo if lower is None else max(lower, self.lo)
        upper = self.hi if upper is None else min(upper, self.hi)
        return (
            None
            if lower > upper
            else self
            if lower == self.lo and upper == self.hi
            else Segment(self.case, self.a, self.b, lower, upper)
        )


class AffinePartitionEngine(PartitionEngine):
    def __init__(self, *args, holes=False, **kw):
        super().__init__(*args, **kw)
        self.holes = holes

    def enum(self, b):
        x, y = b.variables
        ids = {x, y}
        dx = self.d[x]
        if (
            x == y
            or len(b.cases) != len(b.guards)
            or len({i for i, _ in b.guards}) != len(b.guards)
            or ids.intersection(i for i, _ in b.guards)
        ):
            raise ValueError("unsupported overlapping partition")
        if any(v not in (0, 1) or self.d[i].lo < 0 or self.d[i].hi > 1 for i, v in b.guards):
            raise ValueError("not Boolean")
        if any(i not in ids for case in b.cases for r in case for i, _ in r.a):
            raise ValueError("nonlocal row")
        out = []
        eligible = self._guard_support(b)
        for k, case in enumerate(b.cases):
            self.tick(len(case) + len(b.guards) + 1)
            if k not in eligible:
                continue
            terms = []
            eq = None
            for r in case:
                c = d = 0
                for i, v in r.a:
                    if i == x:
                        c = v
                    else:
                        d = v
                terms.append((c, d, r.lo, r.hi))
                if eq is None and r.eq and d and not c % d and not r.lo % d:
                    eq = (-c // d, r.lo // d)
            if eq is None:
                return None
            a, c = eq
            s = Segment(k, a, c, dx.lo, dx.hi)
            for c, d, L, U in terms:
                s = s.restrict(c, d, L, U)
                if s is None:
                    break
            if s is not None:
                out.append(s)
        return out

    def bound(self, i, lo, hi, segments=None, which=0):
        d = self.d[i]
        lo = max(lo, d.lo)
        hi = min(hi, d.hi)
        if lo > hi:
            self.conflict = True
            return
        vs = (
            d.vals
            if d.vals is not None
            else (d.small(self.cap) if self.holes and segments is not None else None)
        )
        if vs is not None:
            self.tick(len(vs) * (len(segments) if segments is not None and self.holes else 1))

            def supported(v):
                if segments is None or not self.holes:
                    return True
                for s in segments:
                    if which == 0:
                        if s.lo <= v <= s.hi:
                            return True
                    elif s.a == 0:
                        if s.b == v:
                            return True
                    elif (v - s.b) % s.a == 0 and s.lo <= (v - s.b) // s.a <= s.hi:
                        return True
                return False

            self.tight(i, (v for v in vs if lo <= v <= hi and supported(v)))
            return
        if (lo, hi) != (d.lo, d.hi):
            self.d[i] = Domain(lo, hi)
            self.changed = True
            self.stats["values_removed"] += d.size - (hi - lo + 1)

    def local(self, j):
        b = self.blocks[j]
        ss = self.s[j]
        if ss is None:
            return
        x, y = b.variables
        dx, dy = self.d[x], self.d[y]
        out = []
        self.tick(len(ss) * (len(b.guards) + 2))
        eligible = self._guard_support(b)
        for s in ss:
            if s.case not in eligible:
                continue
            if s.lo < dx.lo or s.hi > dx.hi:
                s = s.restrict(1, 0, dx.lo, dx.hi)
            if s is not None:
                lower, upper = s.bounds(0, 1)
                if lower < dy.lo or upper > dy.hi:
                    s = s.restrict(0, 1, dy.lo, dy.hi)
            if s is not None:
                out.append(s)
        if not out:
            self.conflict = True
            return
        if out != ss:
            self.changed = True
            self.stats["segments_tightened"] += 1
            self.s[j] = out
        else:
            out = ss
        self.bound(x, min(s.lo for s in out), max(s.hi for s in out), out, 0)
        bs = [s.bounds(0, 1) for s in out]
        self.bound(y, min(v[0] for v in bs), max(v[1] for v in bs), out, 1)
        ks = {s.case for s in out}
        self._tight_guards(b, ks)

    def activity(self, r, index):
        co = dict(r.a)
        used = set()
        parts = []
        # build partner map once lazily; use small row support rather than scanning
        # a long list of incident blocks for every row.
        if not hasattr(self, "neighbors"):
            self.neighbors = defaultdict(dict)
            for j, b in enumerate(self.blocks):
                if self.s[j] is not None:
                    u, v = b.variables
                    self.neighbors[u].setdefault(v, j)
                    self.neighbors[v].setdefault(u, j)
        for x, a in r.a:
            if x in used:
                continue
            nb = self.neighbors.get(x, {})
            scan = nb.keys() if len(nb) < len(co) else co.keys()
            for y in scan:
                self.tick()
                if y in used or y not in nb or y not in co:
                    continue
                j = nb[y]
                b = self.blocks[j]
                u, v = b.variables
                ss = self.s[j]
                c, d = co[u], co[v]
                self.tick(len(ss))
                bs = [s.bounds(c, d) for s in ss]
                if not bs:
                    self.conflict = True
                    return
                parts.append((j, (c, d), min(z[0] for z in bs), max(z[1] for z in bs)))
                used.update((u, v))
                break
        for i, a in r.a:
            if i not in used:
                d = self.d[i]
                lower, upper = sorted((a * d.lo, a * d.hi))
                parts.append((None, (i, a), lower, upper))
        self.tick(len(parts))
        mn = sum(p[2] for p in parts)
        mx = sum(p[3] for p in parts)
        if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
            self.conflict = True
            return
        for j, vals, lo, hi in parts:
            L = None if r.lo is None else r.lo - (mx - hi)
            U = None if r.hi is None else r.hi - (mn - lo)
            if (L is None or L <= lo) and (U is None or U >= hi):
                continue
            if j is not None:
                ss = self.s[j]
                self.tick(len(ss))
                out = [v for s in ss if (v := s.restrict(*vals, L, U)) is not None]
                if not out:
                    self.conflict = True
                    return
                if out != ss:
                    self.s[j] = out
                    self.changed = True
                    self.stats["segments_tightened"] += 1
            else:
                i, a = vals
                d = self.d[i]
                low, high = (
                    (None if L is None else ceildiv(L, a), None if U is None else U // a)
                    if a > 0
                    else (None if U is None else ceildiv(U, a), None if L is None else L // a)
                )
                self.bound(i, d.lo if low is None else low, d.hi if high is None else high)
            if self.conflict:
                return

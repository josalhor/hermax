"""Bounded symbolic propagation for guarded affine relations.

Each complete exactly-one block represents a union of affine images of integer
progressions. Cross-row activity combines disjoint blocks without enumerating
the numeric span. Only hard implications and trusted guard partitions enter.
"""
from dataclasses import dataclass
from collections import defaultdict, Counter
from math import gcd

from .engine import Row, Domain, Exhausted
from .domains import Lattice
from .guarded import valid_partition
from .kernels import align_interval, isolate, linear_congruence, residual_bounds


@dataclass(frozen=True)
class Block:
    variables: tuple  # two non-guard semantic integer IDs
    guards: tuple  # ((Boolean id, active value),...) trusted exact-one
    cases: tuple  # tuple of tuples of Row, same order as guards


@dataclass(frozen=True)
class Result:
    domains: tuple
    supports: tuple
    conflict: bool
    stats: dict


@dataclass(frozen=True)
class Segment:
    case: int
    a: int
    b: int
    lo: int
    hi: int
    step: int = 1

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
        lower, upper = isolate(k, None if L is None else L - b,
                               None if U is None else U - b)
        lower = self.lo if lower is None else max(lower, self.lo)
        upper = self.hi if upper is None else min(upper, self.hi)
        lower, upper = align_interval(lower, upper, self.step, self.lo % self.step)
        return (
            None
            if lower > upper
            else self
            if lower == self.lo and upper == self.hi
            else Segment(self.case, self.a, self.b, lower, upper, self.step)
        )


    def restrict_progressions(self, x, y):
        """Intersect affine rank progressions without enumerating their span."""
        ranks = Lattice(self.lo, self.hi, self.step, self.lo % self.step)
        ranks = ranks.intersect(x.step, x.residue)
        if ranks is None:
            return None
        solution = linear_congruence(self.a, y.residue - self.b, y.step)
        if solution is None:
            return None
        period, residue = solution
        ranks = ranks.intersect(period, residue)
        if ranks is None:
            return None
        return self if (ranks.lo, ranks.hi, ranks.step) == (self.lo, self.hi, self.step) else Segment(
            self.case, self.a, self.b, ranks.lo, ranks.hi, ranks.step
        )


class PartitionEngine:
    def __init__(
        self, domains, rows, blocks, *, work=2_000_000, rounds=6, domain_cap=256, pair_cap=4096, holes=False, lattices=None
    ):
        self.d = list(domains)
        self.rows = tuple(rows)
        self.blocks = tuple(blocks)
        self.limit = work
        self.work = 0
        self.rounds = rounds
        self.cap = domain_cap
        self.pair_cap = pair_cap
        self.s = [None] * len(blocks)
        self.stats = Counter()
        self.conflict = False
        self.changed = False
        self.holes = holes
        self.lattices = None if lattices is None else list(lattices)
        self.neighbors = None

    def tick(self, n=1):
        if self.work + n > self.limit:
            raise Exhausted
        self.work += n

    def _restrict_domain(self, i, lo=None, hi=None, vals=None):
        old = self.d[i]
        new = old.intersect(lo, hi, vals)
        if new is None:
            self.conflict = True
        elif new.size != old.size:
            self.d[i] = new
            self.changed = True
            self.stats["values_removed"] += old.size - new.size

    def _guard_support(self, b):
        required = None
        active = set()
        for k, (i, v) in enumerate(b.guards):
            d = self.d[i]
            if d.contains(v):
                active.add(k)
            if not d.contains(1 - v):
                if required is not None:
                    return set()
                required = k
        return active if required is None else active.intersection((required,))

    def _tight_guards(self, b, ks):
        only = next(iter(ks)) if len(ks) == 1 else None
        for k, (i, a) in enumerate(b.guards):
            if k in ks and only is None:
                continue
            v = a if k == only else 1 - a
            self._restrict_domain(i, v, v)

    def _validate_block(self, b):
        x, y = b.variables
        ids = {x, y}
        if (
            x == y
            or len(b.cases) != len(b.guards)
            or not valid_partition(b.guards)
            or ids.intersection(i for i, _ in b.guards)
        ):
            raise ValueError("unsupported overlapping partition")
        if any(v not in (0, 1) or self.d[i].lo < 0 or self.d[i].hi > 1 for i, v in b.guards):
            raise ValueError("not Boolean")
        if any(i not in ids for case in b.cases for r in case for i, _ in r.a):
            raise ValueError("nonlocal row")

    def enum(self, b):
        self._validate_block(b)
        x, y = b.variables
        dx = self.d[x]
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
                        if s.lo <= v <= s.hi and (v - s.lo) % s.step == 0:
                            return True
                    elif s.a == 0:
                        if s.b == v:
                            return True
                    elif (v - s.b) % s.a == 0:
                        x = (v - s.b) // s.a
                        if s.lo <= x <= s.hi and (x - s.lo) % s.step == 0:
                            return True
                return False

            self._restrict_domain(i, vals=(v for v in vs if lo <= v <= hi and supported(v)))
            return
        self._restrict_domain(i, lo, hi)

    def share_progression(self, i, segments, c, d):
        """Smallest progression containing the union of affine images."""
        self.tick(len(segments))
        origin = segments[0].bounds(c, d)[0]
        step = 0
        for s in segments:
            k = c + d * s.a
            step = gcd(step, k * s.lo + d * s.b - origin)
            if s.lo != s.hi:
                step = gcd(step, k * s.step)
            if step == 1:
                return
        old = self.lattices[i]
        view = self.d[i]
        self.tick(1 + len(old.vals or ()) + len(view.vals or ()))
        new = old.intersect(step or 1, origin, view.lo, view.hi, vals=view.vals)
        if new is None:
            self.conflict = True
        elif new.size < old.size:
            if new.vals is not None or (new.step > 1 and new.size <= self.cap):
                self.tick(new.size)
            self.lattices[i] = new
            self.changed = True
            self.stats["progressions_shared"] += 1
            view = new.small_domain(self.cap)
            self._restrict_domain(i, view.lo, view.hi, view.vals)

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
            if s is not None and self.lattices is not None:
                lx, ly = self.lattices[x], self.lattices[y]
                if lx.step > 1 or ly.step > 1:
                    self.tick(2)
                    restricted = s.restrict_progressions(lx, ly)
                    if restricted != s:
                        self.stats["progression_restrictions"] += 1
                    s = restricted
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
        if self.lattices is not None and not self.conflict:
            self.share_progression(x, out, 1, 0)
            if not self.conflict:
                self.share_progression(y, out, 0, 1)
        ks = {s.case for s in out}
        self._tight_guards(b, ks)

    def candidates(self):
        # Prioritize cross-row combinations connected by local blocks. No dense
        # all-pairs row generation. Pair cap applies before creating rows.
        inc = defaultdict(list)
        out = list(self.rows)
        seen = set(self.rows)
        pairs = set()
        for j, r in enumerate(self.rows):
            self.tick(len(r.a) + 1)
            if r.eq:
                for i, a in r.a:
                    inc[i].append(j)
        for b, s in zip(self.blocks, self.s):
            if s is None:
                continue
            x, y = b.variables
            for i in inc[x]:
                for j in inc[y]:
                    self.tick()
                    if i == j:
                        continue
                    k = tuple(sorted((i, j)))
                    if k in pairs:
                        continue
                    if len(pairs) >= self.pair_cap:
                        return out
                    pairs.add(k)
                    a, c = (self.rows[t] for t in k)
                    for sign in (-1, 1):
                        self.tick(len(a.a) + len(c.a))
                        rhs = a.lo + sign * c.lo
                        r = Row.make(list(a.a) + [(z, v * sign) for z, v in c.a], rhs, rhs)
                        if r not in seen:
                            out.append(r)
                            seen.add(r)
        self.stats["row_pairs"] = len(pairs)
        return out

    def _matching_block(self, x, co, used, index):
        if self.neighbors is None:
            self.neighbors = defaultdict(dict)
            for u, ids in index.items():
                for j in ids:
                    a, b = self.blocks[j].variables
                    self.neighbors[u].setdefault(b if a == u else a, j)
        nb = self.neighbors.get(x, {})
        scan = nb.keys() if len(nb) < len(co) else co.keys()
        for y in scan:
            self.tick()
            if y not in used and y in nb and y in co:
                return nb[y]
        return None

    def _project_block(self, j, c, d):
        ss = self.s[j]
        self.tick(len(ss))
        bounds = [s.bounds(c, d) for s in ss]
        return (c, d), min(lo for lo, _ in bounds), max(hi for _, hi in bounds)

    def _restrict_block(self, j, vals, L, U):
        ss = self.s[j]
        self.tick(len(ss))
        out = [v for s in ss if (v := s.restrict(*vals, L, U)) is not None]
        if not out:
            self.conflict = True
        elif out != ss:
            self.s[j] = out
            self.changed = True
            self.stats["segments_tightened"] += 1

    def _restrict_singleton(self, i, a, L, U):
        d = self.d[i]
        low, high = isolate(a, L, U)
        self.bound(i, d.lo if low is None else low, d.hi if high is None else high)

    def activity(self, r, index):
        """Disjoint-block activity and residual propagation."""
        co = dict(r.a)
        used = set()
        parts = []
        for x, a in r.a:
            if x in used:
                continue
            j = self._matching_block(x, co, used, index)
            if j is None:
                continue
            u, v = self.blocks[j].variables
            if not self.s[j]:
                self.conflict = True
                return
            vals, lo, hi = self._project_block(j, co[u], co[v])
            parts.append((j, vals, lo, hi))
            used.update((u, v))
        for i, a in r.a:
            if i not in used:
                d = self.d[i]
                lo, hi = sorted((a*d.lo, a*d.hi))
                parts.append((None, (i, a), lo, hi))
        self.tick(len(parts))
        mn = sum(p[2] for p in parts)
        mx = sum(p[3] for p in parts)
        if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
            self.conflict = True
            return
        for j, vals, lo, hi in parts:
            L, U = residual_bounds(r.lo, r.hi, mn, mx, lo, hi)
            if (L is None or L <= lo) and (U is None or U >= hi):
                continue
            if j is None:
                self._restrict_singleton(*vals, L, U)
            else:
                self._restrict_block(j, vals, L, U)
            if self.conflict:
                return

    def run(self):
        try:
            for j, b in enumerate(self.blocks):
                self.tick()
                self.s[j] = self.enum(b)
                if self.s[j] is not None:
                    self.stats["blocks"] += 1
                    self.local(j)
                if self.conflict:
                    break
            if not self.conflict:
                rows = self.candidates()
                idx = defaultdict(list)
                for j, b in enumerate(self.blocks):
                    if self.s[j] is not None:
                        for i in b.variables:
                            idx[i].append(j)
                for _ in range(self.rounds):
                    self.changed = False
                    for j in range(len(self.blocks)):
                        self.local(j)
                        if self.conflict:
                            break
                    if self.conflict:
                        break
                    for r in rows:
                        self.tick(len(r.a) + 1)
                        self.activity(r, idx)
                        if self.conflict:
                            break
                    if self.conflict or not self.changed:
                        break
        except Exhausted:
            self.stats["exhausted"] = 1
        return Result(
            tuple(self.d),
            tuple(None if s is None else tuple(s) for s in self.s),
            self.conflict,
            dict(self.stats, work=self.work),
        )

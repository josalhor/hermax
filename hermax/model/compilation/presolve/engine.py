"""Bounded, exact static arithmetic analysis. No solver dependency.

Variables are integer IDs 0..n-1. Rows lo <= sum(a_i*x_i) <= hi;
None is an infinite bound. Only committed permanent hard rows enter learn().
The engine does not mutate an encoder or emit CNF. Batch transforms are separate.
"""

from dataclasses import dataclass
from math import gcd
from functools import reduce
from collections import defaultdict, Counter
from fractions import Fraction


def ceildiv(a, b):
    return -((-a) // b)


def coeff(items):
    z = defaultdict(int)
    for i, a in items.items() if isinstance(items, dict) else items:
        z[i] += a
    return tuple(sorted((i, a) for i, a in z.items() if a))


@dataclass(frozen=True)
class Row:
    a: tuple
    lo: int | None = None
    hi: int | None = None

    @staticmethod
    def make(a, lo=None, hi=None):
        a = coeff(a)
        if a:
            g = reduce(gcd, (abs(v) for _, v in a))
            a = tuple((i, v // g) for i, v in a)
            lo = None if lo is None else ceildiv(lo, g)
            hi = None if hi is None else hi // g
            if a[0][1] < 0:
                a = tuple((i, -v) for i, v in a)
                lo, hi = (None if hi is None else -hi), (None if lo is None else -lo)
        return Row(a, lo, hi)

    @property
    def eq(self):
        return self.lo is not None and self.lo == self.hi

    def holds(self, values):
        s = sum(a * values[i] for i, a in self.a)
        return (self.lo is None or s >= self.lo) and (self.hi is None or s <= self.hi)


@dataclass(frozen=True)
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


class Exhausted(Exception):
    pass


class Engine:
    def __init__(
        self,
        domains,
        *,
        rounds=8,
        work=400_000,
        domain_cap=256,
        eq_support=32,
        eq_bits=128,
        eq_cap=2048,
        graph=True,
        algebra=True,
        finite=True,
        congruence=True,
        propagate=True,
    ):
        self.d = list(domains)
        self.initial = list(domains)
        self.rows = {}
        self.original = []
        self.tables = []
        self.distinct = []
        self.rounds = rounds
        self.limit = work
        self.work = 0
        self.domain_cap = domain_cap
        self.eq_support = eq_support
        self.eq_bits = eq_bits
        self.eq_cap = eq_cap
        self.graph = graph
        self.algebra = algebra
        self.finite = finite
        self.congruence = congruence
        self.propagate = propagate
        self.conflict = False
        self.exhausted = False
        self.stats = Counter()
        self.version = 0
        self.basis = {}
        self.edges = []
        self.graph_cache = {}
        self.source = []  # lightweight audit log, not a proof certificate

    def tick(self, n=1):
        if self.work + n > self.limit:
            self.exhausted = True
            raise Exhausted
        self.work += n

    def fail(self, why):
        self.conflict = True
        self.stats["conflicts"] += 1
        self.source.append(("conflict", why))

    def set_domain(self, i, lo=None, hi=None, vals=None, why=""):
        d = self.d[i]
        lo = d.lo if lo is None else max(d.lo, lo)
        hi = d.hi if hi is None else min(d.hi, hi)
        if lo > hi:
            self.fail(("domain", i, why))
            return False
        if vals is not None:
            # supplied vals is already bounded by domain_cap, membership in old explicit domain is exact
            oldset = None if d.vals is None else set(d.vals)
            vals = tuple(
                sorted(set(v for v in vals if lo <= v <= hi and (oldset is None or v in oldset)))
            )
        elif d.vals is not None:
            vals = tuple(v for v in d.vals if lo <= v <= hi)
        if vals is not None:
            if not vals:
                self.fail(("support", i, why))
                return False
            lo, hi = vals[0], vals[-1]
            if len(vals) == hi - lo + 1 and d.vals is None:
                vals = None
        nd = Domain(lo, hi, vals)
        if nd == d:
            return False
        self.stats["values_removed"] += d.size - nd.size
        self.stats["domain_updates"] += 1
        self.d[i] = nd
        self.version += 1
        self.source.append(("domain", i, nd, why))
        self.graph_cache.clear()
        self.edges = []
        return True

    def add_table(self, x, y, pairs):
        """Trusted exact binary relation (e.g. existing piecewise definition), not arbitrary learned fact.
        Large tables are left to ordinary encoders. Explicit table cost is charged in saturation.
        """
        pairs = tuple(pairs)
        if len(pairs) <= self.domain_cap:
            self.tables.append((x, y, pairs))
            self.version += 1

    def add_distinct(self, variables):
        """Existing hard AllDifferent fact; no matching search, only singleton/partition consequences."""
        v = tuple(variables)
        if len(set(v)) != len(v):
            self.fail("repeated all-different variable")
            return
        self.distinct.append(v)

    def _distinct(self, v):
        self.tick(len(v))
        fixed = [self.d[i].lo for i in v if self.d[i].lo == self.d[i].hi]
        if len(set(fixed)) != len(fixed):
            self.fail("all-different duplicate singleton")
            return
        f = set(fixed)
        union = set()
        complete = True
        for i in v:
            d = self.d[i]
            if d.lo != d.hi:
                vals = d.small(self.domain_cap)
                if vals is not None:
                    self.tick(len(vals))
                    self.set_domain(
                        i, vals=[x for x in vals if x not in f], why="all-different fixed values"
                    )
                else:
                    lo, hi = d.lo, d.hi
                    while lo <= hi and lo in f:
                        lo += 1
                    while lo <= hi and hi in f:
                        hi -= 1
                    self.set_domain(i, lo, hi, why="all-different fixed bounds")
            if self.conflict:
                return
            vals = self.d[i].small(self.domain_cap)
            if vals is None:
                complete = False
            elif complete:
                self.tick(len(vals))
                union.update(vals)
                if len(union) > len(v):
                    complete = False
        if complete:
            if len(union) < len(v):
                self.fail("all-different pigeonhole")
                return
            # permutation over known explicit universe, so total sum is fixed
            self._insert(
                Row.make([(i, 1) for i in v], sum(union), sum(union)), "all-different permutation"
            )

    def _insert(self, r, why):
        if r.lo is not None and r.hi is not None and r.lo > r.hi:
            self.fail(("row bounds", r, why))
            return False
        if not r.a:
            if not r.holds([]):
                self.fail(("constant", r, why))
            return False
        old = self.rows.get(r.a)
        lo, hi = r.lo, r.hi
        if old:
            if old.lo is not None:
                lo = old.lo if lo is None else max(lo, old.lo)
            if old.hi is not None:
                hi = old.hi if hi is None else min(hi, old.hi)
        new = Row(r.a, lo, hi)
        if lo is not None and hi is not None and lo > hi:
            self.fail(("opposite bounds", r, old))
            return False
        if old == new:
            return False
        self.rows[r.a] = new
        self.version += 1
        self.stats["rows_added"] += 1
        self.edges = []
        self.graph_cache.clear()
        self.source.append(("row", new, why))
        return True

    def learn(self, r):
        self.original.append(r)
        self._insert(r, "hard")

    def residual(self, r):
        fixed = 0
        a = []
        for i, v in r.a:
            d = self.d[i]
            if d.lo == d.hi:
                fixed += v * d.lo
            else:
                a.append((i, v))
        return Row.make(
            a, None if r.lo is None else r.lo - fixed, None if r.hi is None else r.hi - fixed
        )

    def activity(self, a):
        lo = hi = 0
        for i, v in a:
            d = self.d[i]
            lo += v * (d.lo if v > 0 else d.hi)
            hi += v * (d.hi if v > 0 else d.lo)
        return lo, hi

    def _prop(self, r):
        self.tick(4 * len(r.a) + 1)
        r = self.residual(r)
        if not r.a:
            if not r.holds([]):
                self.fail(("fixed row", r))
            return
        if r.lo is not None and r.hi is not None and r.lo > r.hi:
            self.fail(("gcd", r))
            return
        mn, mx = self.activity(r.a)
        if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
            self.fail(("activity", r))
            return
        # All residual activities use the same old domains. Stale bounds are weaker, not unsound.
        proposals = []
        for i, a in r.a:
            d = self.d[i]
            vmin = a * (d.lo if a > 0 else d.hi)
            vmax = a * (d.hi if a > 0 else d.lo)
            lower = None if r.lo is None else r.lo - (mx - vmax)
            upper = None if r.hi is None else r.hi - (mn - vmin)
            if a > 0:
                lo = None if lower is None else ceildiv(lower, a)
                hi = None if upper is None else upper // a
            else:
                lo = None if upper is None else ceildiv(upper, a)
                hi = None if lower is None else lower // a
            proposals.append((i, lo, hi))
        for i, lo, hi in proposals:
            self.set_domain(i, lo, hi, why=r)
            if self.conflict:
                return
        if not r.eq:
            return
        if self.congruence and len(r.a) > 1:
            # a_i*x_i = rhs mod gcd(other coefficients), O(s) gcds via prefix/suffix.
            n = len(r.a)
            pre = [0] * (n + 1)
            suf = [0] * (n + 1)
            for k, (_, a) in enumerate(r.a):
                pre[k + 1] = gcd(pre[k], abs(a))
            for k in range(n - 1, -1, -1):
                suf[k] = gcd(suf[k + 1], abs(r.a[k][1]))
            self.tick(3 * n)
            for k, (i, a) in enumerate(r.a):
                g = gcd(pre[k], suf[k + 1])
                h = gcd(abs(a), g)
                if r.lo % h:
                    self.fail(("congruence", r))
                    return
                mod = g // h
                if mod <= 1:
                    continue
                residue = (r.lo // h) * pow(a // h, -1, mod) % mod
                d = self.d[i]
                lo = d.lo + (residue - d.lo) % mod
                hi = d.hi - (d.hi - residue) % mod
                vs = d.small(self.domain_cap) if self.finite else None
                if vs is not None:
                    self.tick(len(vs))
                self.set_domain(
                    i,
                    lo,
                    hi,
                    None if vs is None else [v for v in vs if v % mod == residue],
                    why=("mod", r),
                )
                if self.conflict:
                    return
        if self.finite and len(r.a) == 2:
            (i, a), (j, b) = r.a
            di, dj = self.d[i], self.d[j]
            # Enumerate only if one domain has bounded representation; check the unique counterpart.
            if di.size > dj.size:
                i, j, a, b, di, dj = j, i, b, a, dj, di
            vals = di.small(self.domain_cap)
            if vals is not None:
                self.tick(len(vals) + (len(dj.vals) if dj.vals is not None else 0))
                other = None if dj.vals is None else set(dj.vals)
                p = []
                for x in vals:
                    y, rem = divmod(r.lo - a * x, b)
                    if rem == 0 and dj.lo <= y <= dj.hi and (other is None or y in other):
                        p.append((x, y))
                self.set_domain(i, vals=[x for x, y in p], why=("binary", r))
                self.set_domain(j, vals=[y for x, y in p], why=("binary", r))

    def _table(self, x, y, pairs):
        self.tick(len(pairs) + self.d[x].size if self.d[x].vals is not None else len(pairs))
        dx, dy = self.d[x], self.d[y]
        xs = None if dx.vals is None else set(dx.vals)
        ys = None if dy.vals is None else set(dy.vals)
        self.tick(len(ys) if ys is not None else 0)
        p = [
            (a, b)
            for a, b in pairs
            if dx.lo <= a <= dx.hi
            and dy.lo <= b <= dy.hi
            and (xs is None or a in xs)
            and (ys is None or b in ys)
            and (x != y or a == b)
        ]
        self.set_domain(x, vals=[a for a, b in p], why=("table", x, y))
        self.set_domain(y, vals=[b for a, b in p], why=("table", x, y))

    def _bounded(self, a, b):
        return (
            len(a) <= self.eq_support
            and abs(b).bit_length() <= self.eq_bits
            and all(abs(v).bit_length() <= self.eq_bits for _, v in a)
        )

    def _algebra(self):
        """Sparse, fraction-free echelon plus bounded back reduction. No substitutions into model rows.
        Every stored equation is a consequence, and no rejected wide row is treated as zero.
        """
        basis = {}
        equations = []
        self.basis = {}
        for r in list(self.rows.values()):
            if not r.eq:
                continue
            self.tick(len(r.a) + 1)
            r = self.residual(r)
            if not r.a:
                if r.lo != 0:
                    self.fail(("zero equation", r))
                    return
                continue
            if r.lo != r.hi:
                self.fail(("nondivisible equation", r))
                return
            if self._bounded(r.a, r.lo):
                equations.append(r)
        equations.sort(key=lambda r: (len(r.a), r.a, r.lo))
        # use fixed ID order; sparse rows first to limit fill-in
        for r in equations:
            if len(basis) >= self.eq_cap:
                break
            while r.a:
                i, a = r.a[0]
                if i not in basis:
                    basis[i] = r
                    break
                q = basis[i]
                b = q.a[0][1]
                self.tick(len(r.a) + len(q.a))
                # cancel positive pivot (canonical first coefficient > 0)
                t = Row.make(
                    [(j, v * b) for j, v in r.a] + [(j, -v * a) for j, v in q.a],
                    b * r.lo - a * q.lo,
                    b * r.lo - a * q.lo,
                )
                if t.lo != t.hi:
                    self.fail(("integer elimination", t))
                    return
                if not self._bounded(t.a, t.lo):
                    break
                r = t
            else:
                if r.lo != 0:
                    self.fail(("inconsistent equations", r))
                    return
        # backward reduction; rejected candidates retain previous exact rows.
        for i in sorted(basis, reverse=True):
            r = basis[i]
            for j, a in list(r.a)[1:]:
                if j not in basis:
                    continue
                # coefficient might have changed after another substitution
                a = dict(r.a).get(j, 0)
                if not a:
                    continue
                q = basis[j]
                b = q.a[0][1]
                self.tick(len(r.a) + len(q.a))
                t = Row.make(
                    [(k, v * b) for k, v in r.a] + [(k, -v * a) for k, v in q.a],
                    b * r.lo - a * q.lo,
                    b * r.lo - a * q.lo,
                )
                if t.lo != t.hi:
                    self.fail(("integer elimination", t))
                    return
                if self._bounded(t.a, t.lo):
                    r = t
            basis[i] = r
        self.basis = basis
        for r in basis.values():
            self._insert(r, "linear combination")
            if self.conflict:
                return
        self.stats["basis_rows"] = len(basis)

    def _edges(self):
        # x - y <= c is edge y -> x of length c; zero is virtual vertex n.
        if self.edges:
            return self.edges
        z = len(self.d)
        ed = []
        for r in self.rows.values():
            self.tick(len(r.a) + 1)
            if len(r.a) != 2 or tuple(v for _, v in r.a) != (1, -1):
                continue
            (x, _), (y, _) = r.a
            if r.hi is not None:
                ed.append((y, x, r.hi))
            if r.lo is not None:
                ed.append((x, y, -r.lo))
        if not ed:
            return []
        for i, d in enumerate(self.d):
            ed.extend([(z, i, d.hi), (i, z, -d.lo)])
        self.edges = ed
        return ed

    def _dist(self, src, rev=False):
        key = (src, rev)
        if key in self.graph_cache:
            return self.graph_cache[key]
        e = self._edges()
        n = len(self.d) + 1
        d = [None] * n
        d[src] = 0
        if not e:
            return d
        for k in range(n):
            changed = False
            self.tick(len(e))
            for u, v, w in e:
                if rev:
                    u, v = v, u
                if d[u] is not None and (d[v] is None or d[v] > d[u] + w):
                    d[v] = d[u] + w
                    changed = True
            if not changed:
                break
        else:
            self.fail("negative cycle")
            return d
        # avoid unbounded all-pairs storage
        if len(self.graph_cache) < 8:
            self.graph_cache[key] = d
        return d

    def _graph(self):
        z = len(self.d)
        if not self._edges():
            return
        hi = self._dist(z)
        neglo = self._dist(z, True)
        if self.conflict:
            return
        for i in range(z):
            self.set_domain(i, -neglo[i], hi[i], why="difference graph")

    def saturate(self):
        """Explicitly bounded passes/work. An incomplete result remains sound."""
        self.work = 0
        self.exhausted = False
        try:
            for k in range(self.rounds):
                old = self.version
                if self.graph:
                    self._graph()
                if self.conflict:
                    break
                if self.algebra:
                    self._algebra()
                if self.conflict:
                    break
                if self.propagate:
                    for r in list(self.rows.values()):
                        self._prop(r)
                        if self.conflict:
                            break
                if self.conflict:
                    break
                if self.finite:
                    for v in self.distinct:
                        self._distinct(v)
                        if self.conflict:
                            break
                    if self.conflict:
                        break
                    for x, y, p in self.tables:
                        self._table(x, y, p)
                        if self.conflict:
                            break
                if self.conflict or old == self.version:
                    break
            else:
                self.stats["round_limit"] += 1
        except Exhausted:
            pass
        self.stats["last_work"] = self.work
        return self

    def _bound(self, a):
        mn, mx = self.activity(a)
        r = self.rows.get(a)
        if r:
            if r.lo is not None:
                mn = max(mn, r.lo)
            if r.hi is not None:
                mx = min(mx, r.hi)
        if self.graph and len(a) == 2 and tuple(v for _, v in a) == (1, -1):
            (x, _), (y, _) = a
            if self._edges():
                d = self._dist(y)[x]
                e = self._dist(x)[y]
                if d is not None:
                    mx = min(mx, d)
                if e is not None:
                    mn = max(mn, -e)
        # Exact linear reduction of query modulo known equations, using rational arithmetic.
        # Bounded by number of pivots and coefficient bit caps, not numerical domain sizes.
        if self.algebra and self.basis and len(a) <= self.eq_support:
            p = {i: Fraction(v) for i, v in a}
            c = Fraction(0)
            for i, r in sorted(self.basis.items()):
                if i not in p:
                    continue
                self.tick(len(r.a) + len(p))
                q = p[i] / r.a[0][1]
                c += q * r.lo
                for j, v in r.a:
                    p[j] = p.get(j, 0) - q * v
                    if not p[j]:
                        del p[j]
                if len(p) > self.eq_support or any(
                    max(v.numerator.bit_length(), v.denominator.bit_length()) > self.eq_bits
                    for v in list(p.values()) + [c]
                ):
                    break
            else:
                l, h = self.activity(p.items())
                mn = max(mn, ceildiv((l + c).numerator, (l + c).denominator))
                mx = min(mx, (h + c).numerator // (h + c).denominator)
        return mn, mx

    def ask(self, r):
        """TRUE/FALSE/UNKNOWN under already committed facts. Inconsistent context is distinct.
        Do not learn a target before asking whether that target is redundant.
        """
        if self.conflict:
            return "INCONSISTENT"
        self.work = 0
        try:
            if r.lo is not None and r.hi is not None and r.lo > r.hi:
                return "FALSE"
            if not r.a:
                return "TRUE" if r.holds([]) else "FALSE"
            mn, mx = self.activity(r.a)
            known = self.rows.get(r.a)
            if known:
                if known.lo is not None:
                    mn = max(mn, known.lo)
                if known.hi is not None:
                    mx = min(mx, known.hi)
            if mn > mx:
                return "INCONSISTENT"
            if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
                return "FALSE"
            if (r.lo is None or mn >= r.lo) and (r.hi is None or mx <= r.hi):
                return "TRUE"
            mn, mx = self._bound(r.a)
            if self.conflict or mn > mx:
                return "INCONSISTENT"
            if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
                return "FALSE"
            if (r.lo is None or mn >= r.lo) and (r.hi is None or mx <= r.hi):
                return "TRUE"
        except Exhausted:
            pass
        return "UNKNOWN"

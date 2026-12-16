"""Bounded, exact static arithmetic analysis. No solver dependency.

Variables are integer IDs 0..n-1. Rows lo <= sum(a_i*x_i) <= hi;
None is an infinite bound. Only committed permanent hard rows enter learn().
The engine does not mutate an encoder or emit CNF. Batch transforms are separate.
"""

from dataclasses import dataclass
from math import gcd
from collections import Counter, OrderedDict
from .domains import Domain
from .queries import interval_bounds, classify, WitnessBounds

from .kernels import (
    Budget, Exhausted, activity, align_interval, bounded_equality, ceildiv, coeff, eliminate,
    intersect_bounds, isolate, linear_congruence, other_gcds,
    learn_equality, reduce_query, remember, box_parts, residuals, permutation_support, rearrangement_bounds,
)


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


def range_bounds(ranges, form):
    row = ranges.get(form)
    return (None, None) if row is None else (row.lo, row.hi)


def record_row(ranges, row):
    old = ranges.get(row.a)
    new = merge_row(old, row)
    if new is old or (new.lo is None and new.hi is None):
        return False
    ranges[row.a] = new
    return True


class Engine(Budget):
    def __init__(self, domains, *, rounds=8, work=400000, domain_cap=256, eq_support=32, eq_bits=128, eq_cap=2048, graph=True, algebra=True, finite=True, congruence=True, propagate=True, trace=False, progressions=False, primes=(), cover=False):
        """All caches are instance-local and bounded; warm caches retain logical work charges."""
        if any(p not in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31) for p in primes):
            raise ValueError("unsupported prime")
        self.progressions = progressions
        self.primes = primes
        self.cover = cover
        self.d = [d.progression() for d in domains] if progressions else list(domains)
        self.rows = {}
        self.tables = []
        self.distinct = []
        self.rounds = rounds
        super().__init__(work)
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
        self.stats = Counter()
        self.version = 0
        self.basis = {}
        self.edges = []
        self.graph_cache = {}
        self.source = [] if trace else None
        self.conflict_reason = None
        self._query_cache = OrderedDict()
        self._query_basis = self.basis
        self._prop_cache = OrderedDict()
        self._permutation_queries = set()
        self._algebra_memo = None
        self._edge_rows = None
        self._row_epoch = 0
        self._edge_epoch = -1
        self._edge_scan_cost = 0
        self._graph_extra = OrderedDict()

    def fail(self, why):
        self.conflict = True
        self.stats["conflicts"] += 1
        self.conflict_reason = why
        if self.source is not None:
            self.source.append(("conflict", why))

    def set_domain(self, i, lo=None, hi=None, vals=None, why='', *, step=1, residue=0):
        d = self.d[i]
        nd = d.intersect(lo, hi, vals, step=step, residue=residue)
        if nd is not None and nd is not d and self.progressions:
            nd = nd.progression()
        if nd is None:
            self.fail(('domain restriction', i, why))
            return False
        if nd is d:
            return False
        self.stats['values_removed'] += d.size - nd.size
        self.stats['domain_updates'] += 1
        self.d[i] = nd
        self.version += 1
        if self.source is not None:
            self.source.append(('domain', i, nd, why))
        self.graph_cache.clear()
        self._graph_extra.clear()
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
        """Existing hard AllDifferent fact; bounded finite-domain consequences."""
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
            if (3 <= len(v) <= 10 and len(self._permutation_queries) < 4
                    and sum(self.d[i].size > 1 for i in v) >= 3):
                members = set(v)
                for r in self.rows.values():
                    self.tick(1 + len(r.a))
                    if 2 <= len(r.a) <= 32:
                        self._permutation_activity(r, v, members, union)
                        if self.conflict:
                            return
                    if (not r.eq or len(r.a) != len(v) or r in self._permutation_queries
                            or any(i not in members for i, _ in r.a)
                            or not bounded_equality(r, 10, self.eq_bits)):
                        continue
                    # Reserve exact support work for weighted equalities whose
                    # coefficients are wide relative to the small permutation.
                    co = [a for _, a in r.a]
                    if max(co) - min(co) <= 2 * len(v):
                        continue
                    self._permutation_queries.add(r)
                    meter = Budget(min(120000, self.limit-self.work))
                    try:
                        support = permutation_support(r.a, self.d, union, r.lo, meter.tick)
                    except Exhausted:
                        self.stats["permutation_exhausted"] += 1
                        break
                    finally:
                        self.tick(meter.work)
                    self.stats["permutation_queries"] += 1
                    for i, vals in support:
                        self.set_domain(i, vals=vals, why=("permutation equality", r))
                        if self.conflict:
                            return
                    break

    def _permutation_activity(self, row, variables, members, values):
        weights = {i: a for i, a in row.a if i in members}
        if len(weights) < 2 or (len(weights) == len(variables) and len(set(weights.values())) == 1):
            return  # The ordinary permutation-sum row already covers this case.
        self.tick(len(variables)**2 + len(row.a))
        lo, hi = rearrangement_bounds(sorted(weights.get(i, 0) for i in variables), sorted(values))
        parts = [*box_parts(((i, a) for i, a in row.a if i not in members), self.d),
                 (None, lo, hi)]
        proposals = residuals(row, parts)
        if proposals is None:
            self.fail(("permutation activity", row))
            return
        for key, L, U in proposals:
            if key is not None:
                i, a = key
                self.set_domain(i, *isolate(a, L, U), why=("permutation activity", row))
                if self.conflict:
                    return

    def _insert(self, r, why):
        if r.lo is not None and r.hi is not None and (r.lo > r.hi):
            self.fail(('row bounds', r, why))
            return False
        if not r.a:
            if not r.holds([]):
                self.fail(('constant', r, why))
            return False
        old = self.rows.get(r.a)
        new = merge_row(old, r)
        if new.lo is not None and new.hi is not None and new.lo > new.hi:
            self.fail(('opposite bounds', r, old))
            return False
        if old is new:
            return False
        self.rows[r.a] = new
        self._row_epoch += 1
        self.version += 1
        self.stats['rows_added'] += 1
        self.edges = []
        self.graph_cache.clear()
        self._graph_extra.clear()
        if self.source is not None:
            self.source.append(('row', new, why))
        return True

    def learn(self, r):
        self._insert(r, "hard")

    def residual(self, r):
        """Canonical sparse rows remain ordered when fixed columns are removed."""
        fixed = 0
        a = []
        g = 0
        ordered = True
        prev = None
        for i, v in r.a:
            d = self.d[i]
            if not v or (prev is not None and i <= prev):
                ordered = False
            prev = i
            if d.lo == d.hi:
                fixed += v * d.lo
            else:
                a.append((i, v))
                if g != 1:
                    g = gcd(g, v)
        lo = None if r.lo is None else r.lo - fixed
        hi = None if r.hi is None else r.hi - fixed
        if not ordered:
            return Row.make(a, lo, hi)
        if a and g == 1 and len(a) == len(r.a) and a[0][1] > 0:
            return r
        return Row._ordered(tuple(a), lo, hi, g)

    def activity(self, a):
        return activity(a, self.d)

    def _prop(self, r):
        """Only completed, side-effect-free visits are cached; charge their original work."""
        if len(r.a) > 32:
            return self._prop_uncached(r)
        state = tuple((self.d[i] for i, _ in r.a))
        key = (r, self.finite, self.congruence, self.domain_cap, self.progressions)
        old = self._prop_cache.get(key)
        if old is not None and old[0] == state and (self.work + old[1] <= self.limit):
            self.tick(old[1])
            return
        start = self.work
        version = self.version
        self._prop_uncached(r)
        if not self.conflict and self.version == version and all((d.vals is None or len(d.vals) <= 256 for d in state)):
            remember(self._prop_cache, key, (state, self.work - start), 2048)

    def _prop_uncached(self, r):
        """Compute all proposals from the same old domains. Stale bounds are weaker, not unsound."""
        self.tick(4 * len(r.a) + 1)
        r = self.residual(r)
        if not r.a:
            if not r.holds([]):
                self.fail(('fixed row', r))
            return
        if r.lo is not None and r.hi is not None and (r.lo > r.hi):
            self.fail(('gcd', r))
            return
        proposals = residuals(r, box_parts(r.a, self.d))
        if proposals is None:
            self.fail(('activity', r))
            return
        for (i, a), lo, hi in proposals:
            self.set_domain(i, *isolate(a, lo, hi), why=r)
            if self.conflict:
                return
        # In rank coordinates x = origin + step*k, the other coefficients
        # describe exactly the same modular query. Ordinary intervals use step 1.
        terms = r.a
        origin = 0
        ranked = self.progressions and any(self.d[i].step > 1 for i, _ in terms)
        if ranked:
            self.tick(len(terms))
            terms = tuple((i, a*self.d[i].step) for i, a in r.a)
            origin = sum(a*self.d[i].lo for i, a in r.a)
            if r.lo is not None and r.hi is not None:
                g = gcd(*(a for _, a in terms))
                if ceildiv(r.lo-origin, g) > (r.hi-origin)//g:
                    self.fail(('rank gcd', r))
                    return
        if not r.eq:
            return
        if self.congruence and len(r.a) > 1:
            self.tick(3 * len(r.a))
            for k, g in other_gcds(terms):
                i, a = r.a[k]
                target = r.lo - origin + a*self.d[i].lo if ranked else r.lo
                # Origins must be from the same snapshot as the coefficients.
                solution = linear_congruence(a, target, g)
                if solution is None:
                    self.fail(('congruence', r))
                    return
                mod, residue = solution
                if mod == 1:
                    continue
                d = self.d[i]
                if self.progressions:
                    if (d.step * mod).bit_length() > 256:
                        continue
                    self.tick(1 + len(d.vals or ()))
                    self.set_domain(i, step=mod, residue=residue, why=('mod', r))
                else:
                    lo, hi = align_interval(d.lo, d.hi, mod, residue)
                    vs = d.small(self.domain_cap) if self.finite else None
                    if vs is not None:
                        self.tick(len(vs))
                    self.set_domain(i, lo, hi, None if vs is None else [v for v in vs if v % mod == residue], why=('mod', r))
                if self.conflict:
                    return
        if self.finite and len(r.a) == 2:
            (i, a), (j, b) = r.a
            di, dj = (self.d[i], self.d[j])
            if di.size > dj.size:
                i, j, a, b, di, dj = (j, i, b, a, dj, di)
            vals = di.small(self.domain_cap)
            if vals is not None:
                self.tick(len(vals) + (len(dj.vals) if dj.vals is not None else 0))
                other = None if dj.vals is None else set(dj.vals)
                p = []
                for x in vals:
                    y, rem = divmod(r.lo - a * x, b)
                    if rem == 0 and dj.lo <= y <= dj.hi and (y-dj.lo) % dj.step == 0 and (other is None or y in other):
                        p.append((x, y))
                self._pair_support(i, j, p, ('binary', r))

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
            and (a-dx.lo) % dx.step == 0
            and (b-dy.lo) % dy.step == 0
            and (xs is None or a in xs)
            and (ys is None or b in ys)
            and (x != y or a == b)
        ]
        self._pair_support(x, y, p, ("table", x, y))

    def _pair_support(self, x, y, pairs, why):
        self.set_domain(x, vals=[a for a, b in pairs], why=why)
        self.set_domain(y, vals=[b for a, b in pairs], why=why)

    def _modular(self, p, fill=64):
        # Work in original x coordinates. Include known fixed residues as
        # singleton equations. Drop overly dense rows (sound relaxation).
        basis = {}

        def cancel(a, b, j, v):
            q, c = basis[j]
            self.tick(len(q))
            for k, u in q.items():
                t = (a.get(k, 0) - v*u) % p
                if t:
                    a[k] = t
                else:
                    a.pop(k, None)
            return (b-v*c) % p

        def insert(a, b):
            while a:
                self.tick(len(a) + 1)
                i = min(a)
                v = a[i]
                if i not in basis:
                    inv = pow(v, -1, p)
                    basis[i] = ({j: c * inv % p for j, c in a.items()}, b * inv % p)
                    return
                b = cancel(a, b, i, v)
                if len(a) > fill:
                    return
            if b % p:
                self.fail(("finite field", p))

        for i, d in enumerate(self.d):
            self.tick()
            if d.lo == d.hi or d.step % p == 0:
                insert({i: 1}, d.lo % p)
            if self.conflict:
                return
        for r in self.rows.values():
            self.tick(len(r.a) + 1)
            if not r.eq:
                continue
            a = {i: v % p for i, v in r.a if v % p}
            if len(a) <= fill:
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
                b = cancel(a, b, j, v)
                if len(a) > fill:
                    break
            else:
                basis[i] = a, b
                if len(a) == 1:
                    self.set_domain(i, step=p, residue=b * pow(a[i], -1, p) % p, why=("finite field", p))
                    self.stats["modular_singletons"] += 1
                    if self.conflict:
                        return

    def _cover(self):
        """Definition bounds through the same retained-witness query engine."""
        q = WitnessBounds(self.d, budget=min(20_000, (self.limit-self.work)//2))
        try:
            for k, r in enumerate(self.rows.values()):
                if not q.charge(len(r.a)+1) or not q.add(r, k):
                    return
            for r in self.rows.values():
                if not r.eq or len(r.a) < 3:
                    continue
                for i, a in r.a[:16]:
                    if not q.charge(len(r.a)):
                        return
                    lo, hi = q.bounds((j, c) for j, c in r.a if j != i)
                    lo = None if lo is None else ceildiv(lo.numerator, lo.denominator)
                    hi = None if hi is None else hi.numerator // hi.denominator
                    L = None if hi is None else r.lo-hi
                    U = None if lo is None else r.lo-lo
                    self.set_domain(i, *isolate(a, L, U), why="witness bounds")
                    if self.conflict:
                        return
        finally:
            self.tick(q.work)

    def _algebra(self):
        """Sparse, fraction-free echelon plus bounded back reduction. No substitutions into model rows.
        Every stored equation is a consequence, and no rejected wide row is treated as zero.
        

Reuse only a completed stable rebuild with the same rows, singleton values and policy."""
        signature = (self._row_epoch, tuple(((i, d.lo) for i, d in enumerate(self.d) if d.lo == d.hi)), self.eq_support, self.eq_bits, self.eq_cap)
        memo = self._algebra_memo
        if memo is not None and memo[0] == signature and (self.work + memo[1] <= self.limit):
            self.tick(memo[1])
            self.basis = memo[2]
            self.stats['basis_rows'] = len(self.basis)
            return
        start = self.work
        old_basis = self.basis
        epoch = self._row_epoch
        self._algebra_memo = None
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
                    self.fail(('zero equation', r))
                    return
                continue
            if r.lo != r.hi:
                self.fail(('nondivisible equation', r))
                return
            if bounded_equality(r, self.eq_support, self.eq_bits):
                equations.append(r)
        equations.sort(key=lambda r: (len(r.a), r.a, r.lo))
        for r in equations:
            if len(basis) >= self.eq_cap:
                break
            t = learn_equality(Row, r, basis, self.eq_support, self.eq_bits, self.tick)
            if t is None:
                continue
            if not t.eq:
                self.fail(('integer elimination', t))
                return
            if not t.a and t.lo != 0:
                self.fail(('inconsistent equations', t))
                return
        for i in sorted(basis, reverse=True):
            r = basis[i]
            for j, a in list(r.a)[1:]:
                if j not in basis:
                    continue
                a = dict(r.a).get(j, 0)
                if not a:
                    continue
                q = basis[j]
                b = q.a[0][1]
                self.tick(len(r.a) + len(q.a))
                t = eliminate(Row, r, q, a, b)
                if t.lo != t.hi:
                    self.fail(('integer elimination', t))
                    return
                if bounded_equality(t, self.eq_support, self.eq_bits):
                    r = t
            basis[i] = r
        self.basis = old_basis if tuple(old_basis.items()) == tuple(basis.items()) else basis
        for r in basis.values():
            self._insert(r, 'linear combination')
            if self.conflict:
                return
        self.stats['basis_rows'] = len(basis)
        if self._row_epoch == epoch:
            self._algebra_memo = (signature, self.work - start, self.basis)

    def _edges(self):
        """Cache row edges separately from domain-dependent edges; replay scan charges."""
        if self.edges:
            return self.edges
        z = len(self.d)
        if self._edge_epoch == self._row_epoch and self.work + self._edge_scan_cost <= self.limit:
            self.tick(self._edge_scan_cost)
            ed = list(self._edge_rows)
        else:
            start = self.work
            ed = []
            for r in self.rows.values():
                self.tick(len(r.a) + 1)
                if len(r.a) != 2 or r.a[0][1] != 1 or r.a[1][1] != -1:
                    continue
                (x, _), (y, _) = r.a
                if r.hi is not None:
                    ed.append((y, x, r.hi))
                if r.lo is not None:
                    ed.append((x, y, -r.lo))
            self._edge_rows = tuple(ed)
            self._edge_epoch = self._row_epoch
            self._edge_scan_cost = self.work - start
        if not ed:
            return []
        for i, d in enumerate(self.d):
            ed.extend([(z, i, d.hi), (i, z, -d.lo)])
        self.edges = ed
        return ed

    def _dist(self, src, rev=False):
        """Extra cached distances replay the original work; the first eight retain their old behavior."""
        key = (src, rev)
        if key in self.graph_cache:
            return self.graph_cache[key]
        e = self._edges()
        n = len(self.d) + 1
        d = [None] * n
        d[src] = 0
        if not e:
            return d
        cached = self._graph_extra.get(key)
        if cached is not None and self.work + cached[1] <= self.limit:
            self.tick(cached[1])
            return cached[0].copy()
        start = self.work
        arcs = [(v, u, w) for u, v, w in e] if rev else e
        for k in range(n):
            changed = False
            self.tick(len(e))
            for u, v, w in arcs:
                du = d[u]
                if du is None:
                    continue
                candidate = du + w
                dv = d[v]
                if dv is None or dv > candidate:
                    d[v] = candidate
                    changed = True
            if not changed:
                break
        else:
            self.fail('negative cycle')
            return d
        if len(self.graph_cache) < 8:
            self.graph_cache[key] = d
        elif n <= 4096:
            remember(self._graph_extra, key, (d.copy(), self.work - start), 8)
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
                if self.cover:
                    self._cover()
                if self.conflict:
                    break
                for p in self.primes:
                    self._modular(p)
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
        """Cache only the reduced expression, never the domain-dependent bounds."""
        mn, mx = interval_bounds(a, self.d, self.rows.get(a))
        if self.graph and len(a) == 2 and (tuple((v for _, v in a)) == (1, -1)):
            (x, _), (y, _) = a
            if self._edges():
                d = self._dist(y)[x]
                e = self._dist(x)[y]
                if d is not None:
                    mx = min(mx, d)
                if e is not None:
                    mn = max(mn, -e)
        if self.algebra and self.basis and (len(a) <= self.eq_support):
            if self._query_basis is not self.basis:
                self._query_basis = self.basis
                self._query_cache.clear()
            key = (a, self.eq_support, self.eq_bits)
            cached = self._query_cache.get(key)
            if cached is not None and self.work + cached[1] <= self.limit:
                form, cost = cached
                self.tick(cost)
            else:
                start = self.work
                form = reduce_query(a, self.basis, self.eq_support, self.eq_bits, self.tick)
                if len(a) <= 128 and self.eq_bits <= 4096 and (form is None or (len(form[0]) <= 128 and form[2].bit_length() <= 4096)):
                    remember(self._query_cache, key, (form, self.work - start), 512)
            if form is not None:
                p, c, d = form
                l, h = self.activity(p)
                mn = max(mn, ceildiv(l + c, d))
                mx = min(mx, (h + c) // d)
        return (mn, mx)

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
            answer = classify(r, *interval_bounds(r.a, self.d, self.rows.get(r.a)))
            if answer != "UNKNOWN":
                return answer
            mn, mx = self._bound(r.a)
            return "INCONSISTENT" if self.conflict else classify(r, mn, mx)
        except Exhausted:
            pass
        return "UNKNOWN"

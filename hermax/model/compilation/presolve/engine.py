"""Bounded, exact static arithmetic analysis. No solver dependency.

Variables are integer IDs 0..n-1. Rows lo <= sum(a_i*x_i) <= hi;
None is an infinite bound. Only committed permanent hard rows enter learn().
The engine does not mutate an encoder or emit CNF. Batch transforms are separate.
"""

from math import gcd
from itertools import combinations
from collections import OrderedDict, defaultdict
from .domains import Domain as Domain, Propagation
from .rows import Row, merge_row, range_bounds as range_bounds, record_row as record_row
from .queries import interval_bounds, classify, WitnessBounds

from .kernels import (
    Budget,
    Exhausted,
    activity,
    align_interval,
    bounded_equality,
    ceildiv,
    eliminate,
    isolate,
    linear_congruence,
    other_gcds,
    learn_equality,
    reduce_query,
    remember,
    ReplayCache,
    box_parts,
    Activity,
    permutation_support,
    rearrangement_bounds,
    filter_domains,
    difference_edges,
    DifferenceGraph,
    Cardinality,
    Language,
    cardinality_support,
    language_support,
    language_bounds,
    join_tables,
    table_columns,
    project_tuple,
)


class Engine(Propagation):
    def __init__(
        self,
        domains,
        *,
        rounds=8,
        work=400000,
        domain_cap=256,
        eq_support=32,
        eq_bits=128,
        eq_cap=2048,
        graph=True,
        algebra=True,
        finite=True,
        congruence=True,
        propagate=True,
        trace=False,
        progressions=False,
        primes=(),
        cover=False,
    ):
        """All caches are instance-local and bounded; warm caches retain logical work charges."""
        if any(p not in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31) for p in primes):
            raise ValueError("unsupported prime")
        super().__init__(
            (d.progression() for d in domains) if progressions else domains, work, progressions
        )
        self.primes = primes
        self.cover = cover
        self.rows = {}
        self.tables = []
        self.distinct = []
        self.structured = []
        self._table_index = None
        self.rounds = rounds
        self.domain_cap = domain_cap
        self.eq_support = eq_support
        self.eq_bits = eq_bits
        self.eq_cap = eq_cap
        self.graph = graph
        self.algebra = algebra
        self.finite = finite
        self.congruence = congruence
        self.propagate = propagate
        self.basis = {}
        self._difference_graph = None
        self._difference_rows = {}
        self._row_cost = 0
        self.source = [] if trace else None
        self.conflict_reason = None
        self._query_cache = ReplayCache(512)
        self._query_basis = self.basis
        self._table_support_cache = OrderedDict()
        self._permutation_queries = set()
        self._algebra_memo = ReplayCache(1)
        self._row_epoch = 0

    def fail(self, why):
        self.conflict = True
        self.stats["conflicts"] += 1
        self.conflict_reason = why
        if self.source is not None:
            self.source.append(("conflict", why))

    def domain_updated(self, i, domain, why):
        self.stats["domain_updates"] += 1
        if self.source is not None:
            self.source.append(("domain", i, domain, why))
        self._difference_graph = None

    def add_table(self, x, y, pairs):
        """Trusted exact binary relation (e.g. existing piecewise definition), not arbitrary learned fact.
        Large tables are left to ordinary encoders. Explicit table cost is charged in saturation.
        """
        self.add_relation((x, y), pairs)

    def add_relation(self, members, tuples):
        """Same relation record as committed history; None denotes AllDifferent."""
        if tuples is None:
            self.add_distinct(members)
            return
        if isinstance(tuples, (Cardinality, Language)):
            self.structured.append((tuple(members), tuples))
            self.version += 1
            return
        members, tuples = tuple(members), tuple(map(tuple, tuples))
        if not members or len(members) > 16 or len(tuples) > self.domain_cap:
            return
        if any(len(t) != len(members) for t in tuples):
            raise ValueError("invalid finite relation arity")
        if len(set(members)) != len(members):
            columns = tuple(dict.fromkeys(members))
            positions = table_columns(members, columns)
            aliases = table_columns(members, members)
            tuples = tuple(t for t in tuples if all(t[j] == t[k] for j, k in enumerate(aliases)))
            tuples = tuple(project_tuple(t, positions) for t in tuples)
            members = columns
        self.tables.append((members, tuples))
        self._table_index = None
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
            if (
                3 <= len(v) <= 10
                and len(self._permutation_queries) < 4
                and sum(self.d[i].size > 1 for i in v) >= 3
            ):
                members = set(v)
                for r in self.rows.values():
                    self.tick(1 + len(r.a))
                    if 2 <= len(r.a) <= 32:
                        self._permutation_activity(r, v, members, union)
                        if self.conflict:
                            return
                    if (
                        not r.eq
                        or len(r.a) != len(v)
                        or r in self._permutation_queries
                        or any(i not in members for i, _ in r.a)
                        or not bounded_equality(r, 10, self.eq_bits)
                    ):
                        continue
                    # Reserve exact support work for weighted equalities whose
                    # coefficients are wide relative to the small permutation.
                    co = [a for _, a in r.a]
                    if max(co) - min(co) <= 2 * len(v):
                        continue
                    self._permutation_queries.add(r)
                    meter = Budget(min(120000, self.limit - self.work))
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

    def _matching(self, variables):
        """Share exact matching support with the native global encoders."""
        n = len(variables)
        if not 3 <= n <= 64:
            return
        sizes = [self.d[i].size for i in variables]
        if max(sizes) > self.domain_cap or sum(sizes) > 2048:
            return
        if min(sizes) >= n and n > 16:
            return
        first = self.d[variables[0]]
        if all(self.d[i] == first for i in variables):
            if first.size == n or first.size > 32:
                return  # Existing permutation bounds, or outside query cap.
        self.tick(n)
        ds = [self.d[i].small(self.domain_cap) for i in variables]
        meter = Budget(min(20000, self.limit - self.work))
        try:
            if min(sizes) < n:
                meter.tick((n + 8) * sum(sizes))
                supported = filter_domains(ds)
                if supported is None:
                    self.fail("all-different matching")
                    return
                for i, d, keep in zip(variables, ds, supported):
                    if keep is not d:
                        self.set_domain(i, vals=keep, why="all-different matching")
                        if self.conflict:
                            return
                ds = [self.d[i].small(self.domain_cap) for i in variables]
            if n > 16 or len(set().union(*ds)) > 32:
                return
            self._activity_rows(
                self.rows.values(),
                meter,
                lambda a: a.assignment(variables, ds, meter.tick),
                extend=True,
                box_first=True,
            )
        except Exhausted:
            pass
        finally:
            self.tick(meter.work)

    def _activity_rows(
        self,
        rows,
        meter,
        project,
        *,
        why="correlated activity",
        extend=False,
        box_first=False,
        charge_sparse=False,
    ):
        """One projection/propagation path for every correlated relation.

        Projectors reserve disjoint columns and may attach residual callbacks.
        A failed optional query cannot leak a partially computed contribution.
        """
        for row in rows:
            meter.tick(1 + len(row.a))
            activity = Activity(row)
            project(activity)
            if self.conflict:
                return
            if activity.parts or charge_sparse:
                if charge_sparse:
                    self.tick(len(activity.parts) + len(activity.co.keys() - activity.used))
                if extend and activity.parts:
                    self.extend_activity(activity, meter, distinct=charge_sparse)
                self.propagate_parts(
                    row,
                    activity.complete(self.d, box_first=box_first),
                    why,
                    charge_sparse=charge_sparse,
                )
                if self.conflict:
                    return

    def _structured_projection(self, relation, meter):
        members, spec = relation
        if isinstance(spec, Language):
            return lambda a: a.correlate(
                members,
                lambda w: language_bounds(spec, w, meter.tick, [self.d[i] for i in members]),
            )
        if not (spec.counted and spec.closed):
            return
        split = len(members) - len(spec.values)
        if not 2 <= split <= 16 or len(set(members)) != len(members):
            return
        counts = tuple((v, i, self.d[i]) for v, i in zip(spec.values, members[split:]))
        if sum(min(split, d.hi) for _, _, d in counts) > 32 or any(
            self.d[i].size > 32 for i in members[:split]
        ):
            return
        ds = [self.d[i].small(32) for i in members[:split]]
        return lambda a: a.assignment(members[:split], ds, meter.tick, counts=counts)

    def _structured_activity(self, relation):
        if not self.rows:
            return
        meter = Budget(min(20000, self.limit - self.work))
        project = self._structured_projection(relation, meter)
        if project is None:
            return
        try:
            self._activity_rows(self.rows.values(), meter, project, extend=True, box_first=True)
        except Exhausted:
            pass
        finally:
            self.tick(meter.work)

    def extend_activity(self, activity, budget, *, distinct=False):
        """Add disjoint finite contributions, using only private hard facts."""
        if self._table_index is None and not (distinct and (self.distinct or self.structured)):
            return
        meter = Budget(min(2000, budget.limit - budget.work))
        try:
            if self._table_index is not None:
                activity.tables(self.tables, self._table_index, meter.tick)
            if distinct:
                for v in self.distinct:
                    meter.tick(1 + len(v))
                    if (
                        not 3 <= len(v) <= 16
                        or not activity.used.isdisjoint(v)
                        or sum(i in activity.co for i in v) < 2
                    ):
                        continue
                    ds = [self.d[i].small(32) for i in v]
                    if any(d is None for d in ds) or len(set().union(*ds)) > 32:
                        continue
                    activity.assignment(v, ds, meter.tick)
                for relation in self.structured:
                    members, _ = relation
                    meter.tick(1 + len(members))
                    if (
                        not activity.used.isdisjoint(members)
                        or sum(i in activity.co for i in members) < 2
                    ):
                        continue
                    project = self._structured_projection(relation, meter)
                    if project is not None:
                        project(activity)
        except Exhausted:
            pass
        finally:
            budget.tick(meter.work)

    def _permutation_activity(self, row, variables, members, values):
        activity = Activity(row)
        weights = [activity.co[i] for i in variables if i in activity.co]
        if len(weights) < 2 or (len(weights) == len(variables) and len(set(weights)) == 1):
            return  # The ordinary permutation-sum row already covers this case.
        self.tick(len(variables) ** 2 + len(row.a))
        activity.add(
            members,
            None,
            *rearrangement_bounds(sorted(activity.co.get(i, 0) for i in variables), sorted(values)),
        )
        self.extend_activity(activity, self)
        self.propagate_parts(row, activity.complete(self.d, box_first=True), "permutation activity")

    def _insert(self, r, why):
        if r.impossible:
            self.fail(("row bounds", r, why))
            return False
        if not r.a:
            if not r.holds([]):
                self.fail(("constant", r, why))
            return False
        old = self.rows.get(r.a)
        new = merge_row(old, r)
        if new.impossible:
            self.fail(("opposite bounds", r, old))
            return False
        if old is new:
            return False
        self.rows[r.a] = new
        if old is None:
            self._row_cost += 1 + len(r.a)
        if len(r.a) == 2 and r.a[0][1] == 1 and r.a[1][1] == -1:
            self._difference_rows[r.a] = tuple(difference_edges(new))
        self._row_epoch += 1
        self.version += 1
        self.stats["rows_added"] += 1
        self._difference_graph = None
        if self.source is not None:
            self.source.append(("row", new, why))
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
        """Compute all proposals from the same old domains. Stale bounds are weaker, not unsound."""
        self.tick(4 * len(r.a) + 1)
        r = self.residual(r)
        if not r.a:
            if not r.holds([]):
                self.fail(("fixed row", r))
            return
        if r.impossible:
            self.fail(("gcd", r))
            return
        self.propagate_parts(r, box_parts(r.a, self.d), "activity")
        if self.conflict:
            return
        # In rank coordinates x = origin + step*k, the other coefficients
        # describe exactly the same modular query. Ordinary intervals use step 1.
        terms = r.a
        origin = 0
        ranked = self.progressions and any(self.d[i].step > 1 for i, _ in terms)
        if ranked:
            self.tick(len(terms))
            terms = tuple((i, a * self.d[i].step) for i, a in r.a)
            origin = sum(a * self.d[i].lo for i, a in r.a)
            if r.lo is not None and r.hi is not None:
                g = gcd(*(a for _, a in terms))
                if ceildiv(r.lo - origin, g) > (r.hi - origin) // g:
                    self.fail(("rank gcd", r))
                    return
        if not r.eq:
            return
        if self.congruence and len(r.a) > 1:
            self.tick(3 * len(r.a))
            for k, g in other_gcds(terms):
                i, a = r.a[k]
                target = r.lo - origin + a * self.d[i].lo if ranked else r.lo
                # Origins must be from the same snapshot as the coefficients.
                solution = linear_congruence(a, target, g)
                if solution is None:
                    self.fail(("congruence", r))
                    return
                mod, residue = solution
                if mod == 1:
                    continue
                d = self.d[i]
                if self.progressions:
                    if (d.step * mod).bit_length() > 256:
                        continue
                    self.tick(1 + len(d.vals or ()))
                    self.set_domain(i, step=mod, residue=residue, why=("mod", r))
                else:
                    lo, hi = align_interval(d.lo, d.hi, mod, residue)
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
                    if (
                        rem == 0
                        and dj.lo <= y <= dj.hi
                        and (y - dj.lo) % dj.step == 0
                        and (other is None or y in other)
                    ):
                        p.append((x, y))
                self._support((i, j), p, ("binary", r))

    def _support(self, members, tuples, why, *, filtered_support=None):
        if not tuples:
            self.fail(why)
            return
        columns = zip(*tuples) if filtered_support is None else filtered_support
        for i, vals in zip(members, columns):
            # Cached projections were filtered against these exact domains.
            if filtered_support is not None and len(vals) == self.d[i].size:
                continue
            self.set_domain(i, vals=vals, why=why)
            if self.conflict:
                return

    def _structured(self, members, spec):
        meter = Budget(min(30000, self.limit - self.work))
        try:
            if isinstance(spec, Language):
                support = language_support(spec, [self.d[i] for i in members], meter.tick)
                bounds, count_ids = (), ()
            else:
                split = len(members) - len(spec.values) if spec.counted else len(members)
                items, count_ids = members[:split], members[split:]
                if len(items) > 64 or sum(self.d[i].size for i in items) > 2048:
                    return
                meter.tick(sum(self.d[i].size for i in items) + len(count_ids))
                result = cardinality_support(
                    spec,
                    [self.d[i].small(2048) for i in items],
                    [self.d[i] for i in count_ids],
                    meter,
                )
                if result is None:
                    self.fail("cardinality support")
                    return
                support, bounds = result
                members = items
            if support is None:
                self.fail("language support")
                return
            for i, vals in zip(members, support):
                self.set_domain(i, vals=vals, why="structured support")
                if self.conflict:
                    return
            for i, (lo, hi) in zip(count_ids, bounds):
                self.set_domain(i, lo, hi, why="occurrence bounds")
                if self.conflict:
                    return
        except Exhausted:
            return False
        finally:
            self.tick(meter.work)

    def _prepare_tables(self):
        if self._table_index is not None:
            return
        merged, groups, templates = [], {}, {}
        # Small correlated components can afford multi-column join discovery.
        # Large pure table networks retain inexpensive functional-key joins.
        general = len(self.tables) <= 256
        reserve = sum(2 * len(m) + len(t) for m, t in self.tables)
        meter = Budget(min(20000, max(0, self.limit - self.work - reserve) // 4))

        def template(ts):
            cached = templates.get(ts)
            if cached is None:
                cached = ts, tuple(j for j, c in enumerate(zip(*ts)) if len(set(c)) == len(ts))
                templates[ts] = cached
            return cached

        def signatures(members, functional):
            yield from ((members[i],) for i in functional)
            if general:
                yield from combinations(sorted(members), 2)

        for members, tuples in self.tables:
            self.tick(len(members) + len(tuples))
            tuples, functional = template(tuples)
            signatures_now = tuple(signatures(members, functional))
            joined = None
            if signatures_now and meter.charge(len(signatures_now)):
                k = next((groups[s] for s in signatures_now if s in groups), None)
                if k is not None:
                    left = merged[k]
                    joined = join_tables(
                        left, (members, tuples), max(len(left[1]), len(tuples)), meter
                    )
            if joined is None:
                k = len(merged)
                merged.append((members, tuples))
            else:
                members, tuples = joined
                tuples, functional = template(tuples)
                merged[k] = members, tuples
                signatures_now = tuple(signatures(members, functional))
                self.stats["table_joins"] += 1
            groups.update(dict.fromkeys(signatures_now, k))
        self.tick(meter.work)
        index = defaultdict(list)
        for k, (members, _) in enumerate(merged):
            self.tick(len(members))
            for i in members:
                index[i].append(k)
        self.tables, self._table_index = merged, index

    def _table(self, k):
        members, tuples = self.tables[k]
        ds = tuple(self.d[i] for i in members)
        key = tuples, ds
        cached = self._table_support_cache.get(key)
        if cached is None:
            self.tick(len(tuples) * len(members) + sum(len(d.vals or ()) for d in ds))
            explicit = [None if d.vals is None else set(d.vals) for d in ds]
            out = tuple(
                t
                for t in tuples
                if all(
                    d.lo <= v <= d.hi and (v - d.lo) % d.step == 0 and (vs is None or v in vs)
                    for d, v, vs in zip(ds, t, explicit)
                )
            )
            cached = out, tuple(frozenset(col) for col in zip(*out))
            remember(self._table_support_cache, key, cached, 256)
        else:
            self.tick(len(tuples) + len(ds))
            self.stats["table_template_hits"] += 1
        self._restrict_table(k, cached[0], ("table", members), cached[1])

    def _restrict_table(self, k, tuples, why, support=None):
        members, old = self.tables[k]
        if len(tuples) < len(old):
            self.tables[k] = members, tuples
            self.version += 1
        self._support(members, tuples, why, filtered_support=support)

    def _table_activity(self):
        def restrict(k, values, lo, hi):
            members, tuples = self.tables[k]
            self.tick(len(tuples) * (1 + len(members)))
            self._restrict_table(
                k,
                tuple(
                    t
                    for t, v in zip(tuples, values)
                    if (lo is None or lo <= v) and (hi is None or v <= hi)
                ),
                "table activity",
            )

        self._activity_rows(
            self.rows.values(),
            self,
            lambda a: a.tables(self.tables, self._table_index, self.tick, restrict=restrict)
            if len(a.co) >= 2
            else None,
            why="table activity",
        )

    def _modular(self, p, fill=64):
        # Work in original x coordinates. Include known fixed residues as
        # singleton equations. Drop overly dense rows (sound relaxation).
        basis = {}

        def cancel(a, b, j, v):
            q, c = basis[j]
            self.tick(len(q))
            for k, u in q.items():
                t = (a.get(k, 0) - v * u) % p
                if t:
                    a[k] = t
                else:
                    a.pop(k, None)
            return (b - v * c) % p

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
                    self.set_domain(
                        i, step=p, residue=b * pow(a[i], -1, p) % p, why=("finite field", p)
                    )
                    self.stats["modular_singletons"] += 1
                    if self.conflict:
                        return

    def _cover(self):
        """Definition bounds through the same retained-witness query engine."""
        q = WitnessBounds(self.d, budget=min(20_000, (self.limit - self.work) // 2))
        try:
            for k, r in enumerate(self.rows.values()):
                if not q.charge(len(r.a) + 1) or not q.add(r, k):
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
                    L = None if hi is None else r.lo - hi
                    U = None if lo is None else r.lo - lo
                    self.set_domain(i, *isolate(a, L, U), why="witness bounds")
                    if self.conflict:
                        return
        finally:
            self.tick(q.work)

    def _algebra(self):
        """Sparse, fraction-free echelon plus bounded back reduction. No substitutions into model rows.
                Every stored equation is a consequence, and no rejected wide row is treated as zero.


        Reuse only a completed stable rebuild with the same rows, singleton values and policy."""
        signature = (
            self._row_epoch,
            tuple(((i, d.lo) for i, d in enumerate(self.d) if d.lo == d.hi)),
            self.eq_support,
            self.eq_bits,
            self.eq_cap,
        )
        memo = self._algebra_memo.replay(signature, self)
        if memo is not None:
            self.basis = memo[0]
            self.stats["basis_rows"] = len(self.basis)
            return
        start = self.work
        old_basis = self.basis
        epoch = self._row_epoch
        self._algebra_memo.clear()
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
                self.fail(("integer elimination", t))
                return
            if not t.a and t.lo != 0:
                self.fail(("inconsistent equations", t))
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
                    self.fail(("integer elimination", t))
                    return
                if bounded_equality(t, self.eq_support, self.eq_bits):
                    r = t
            basis[i] = r
        self.basis = old_basis if tuple(old_basis.items()) == tuple(basis.items()) else basis
        for r in basis.values():
            self._insert(r, "linear combination")
            if self.conflict:
                return
        self.stats["basis_rows"] = len(basis)
        if self._row_epoch == epoch:
            self._algebra_memo.save(signature, self.basis, self, start)

    def _graph_snapshot(self):
        if self._difference_graph is None:
            # Retain the former row scan charge even though edges are indexed.
            self.tick(self._row_cost)
            edges = tuple(e for group in self._difference_rows.values() for e in group)
            if edges:
                self._difference_graph = DifferenceGraph(self.d, edges, self)
        return self._difference_graph

    def _graph(self):
        graph = self._graph_snapshot()
        if graph is None:
            return
        narrowed, bad = graph.bounds()
        if bad:
            self.fail("difference graph")
            return
        for i, d in enumerate(narrowed):
            self.set_domain(i, d.lo, d.hi, why="difference graph")

    def _visit_row(self, r):
        self.visit(
            self._prop,
            (r, self.finite, self.congruence, self.domain_cap, self.progressions),
            (i for i, _ in r.a),
            r,
        )

    def _visit_table(self, k):
        members, tuples = self.tables[k]
        self.visit(self._table, (k, tuples, self.progressions), members, k)

    def _visit_structured(self, relation):
        members, spec = relation
        self.visit(self._structured, (members, spec, self.progressions), members, members, spec)

    def _round(self):
        for enabled, operation in (
            (self.graph, self._graph),
            (self.algebra, self._algebra),
            (self.propagate, lambda: self.each(self._visit_row, list(self.rows.values()))),
            (self.cover, self._cover),
        ):
            if enabled:
                operation()
            if self.conflict:
                return
        if not self.each(self._modular, self.primes) or not self.finite:
            return
        if not self.each(self._distinct, self.distinct):
            return
        if self.tables:
            self._prepare_tables()
            if not self.each(self._visit_table, range(len(self.tables))):
                return
            self._table_activity()
        if not self.conflict and self.each(self._visit_structured, self.structured):
            if self.each(self._matching, self.distinct):
                self.each(self._structured_activity, self.structured)

    def saturate(self, *, work=None, rounds=None):
        self.run_phase(self._round, work=work, rounds=rounds)
        self.stats["last_work"] = self.work
        return self

    def _bound(self, a, initial=None):
        """Cache only the reduced expression, never the domain-dependent bounds."""
        mn, mx = interval_bounds(a, self.d, self.rows.get(a)) if initial is None else initial
        if self.graph and len(a) == 2 and (tuple((v for _, v in a)) == (1, -1)):
            (x, _), (y, _) = a
            graph = self._graph_snapshot()
            if graph is not None:
                d, e = graph.distances(y), graph.distances(x)
                if d is None or e is None:
                    self.fail("negative cycle")
                else:
                    mx, mn = min(mx, d[x]), max(mn, -e[y])
        if self.algebra and self.basis and (len(a) <= self.eq_support):
            if self._query_basis is not self.basis:
                self._query_basis = self.basis
                self._query_cache.clear()
            key = (a, self.eq_support, self.eq_bits)
            cached = self._query_cache.replay(key, self)
            if cached is not None:
                form = cached[0]
            else:
                start = self.work
                form = reduce_query(a, self.basis, self.eq_support, self.eq_bits, self.tick)
                if (
                    len(a) <= 128
                    and self.eq_bits <= 4096
                    and (form is None or (len(form[0]) <= 128 and form[2].bit_length() <= 4096))
                ):
                    self._query_cache.save(key, form, self, start)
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
            if r.impossible:
                return "FALSE"
            initial = interval_bounds(r.a, self.d, self.rows.get(r.a))
            answer = classify(r, *initial)
            if answer != "UNKNOWN":
                return answer
            mn, mx = self._bound(r.a, initial)
            return "INCONSISTENT" if self.conflict else classify(r, mn, mx)
        except Exhausted:
            pass
        return "UNKNOWN"

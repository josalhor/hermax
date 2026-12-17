"""Exact arithmetic kernels. No solver or compiled dependency.

These helpers preserve the reference pivot order, per-rational coefficient
caps, and abstract work accounting; they do not choose new deduction rules.
"""

from dataclasses import dataclass
from math import gcd
from functools import partial
from heapq import heappush, heappop
from collections import defaultdict, deque, OrderedDict
from itertools import chain, islice


class Exhausted(Exception):
    pass


class Incidence:
    """Append-only records with stable local IDs and deduplicated keys."""

    def __init__(self):
        self.items = []
        self.by_atom = defaultdict(list)
        self.keys = set()

    def add(self, item, atoms):
        if item in self.keys:
            return False
        self.keys.add(item)
        k = len(self.items)
        self.items.append(item)
        self.index(self.by_atom, atoms, k)
        return True

    @staticmethod
    def index(mapping, atoms, key):
        for i in dict.fromkeys(atoms):
            mapping[i].append(key)

    def incident(self, atom):
        return (self.items[k] for k in self.by_atom.get(atom, ()))


class Budget:
    """One bounded work counter; callers choose the allowance and fallback."""

    def __init__(self, limit, used=0):
        self.limit, self.work = limit, used
        self.exhausted = False

    def charge(self, n):
        if self.work + n > self.limit:
            return False
        self.work += n
        return True

    def tick(self, n=1):
        if self.work + n > self.limit:
            self.exhausted = True
            raise Exhausted
        self.work += n


def remember(cache, key, value, cap):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > cap:
        cache.popitem(last=False)


class ReplayCache(OrderedDict):
    """Completed results only; a warm hit must fit the original work budget."""

    def __init__(self, cap):
        super().__init__()
        self.cap = cap

    def replay(self, key, meter, valid=lambda value: True):
        entry = self.get(key)
        if entry is not None and valid(entry[0]) and meter.charge(entry[1]):
            return entry

    def save(self, key, value, meter, start):
        remember(self, key, (value, meter.work - start), self.cap)


def combine_terms(items):
    """Merge a stream of (owner, coefficient) pairs in encounter order."""
    out = {}
    for owner, a in items:
        out[owner] = out.get(owner, 0) + a
    return {i: a for i, a in out.items() if a}


def combine_owned(items, key=id):
    """Combine coefficients of objects by a caller-approved identity."""
    merged = {}
    for owner, a in items:
        k = key(owner)
        merged[k] = owner, a + (merged[k][1] if k in merged else 0)
    return [(owner, a) for owner, a in merged.values() if a]


def subtract_terms(target, terms, factor):
    """In-place sparse affine subtraction, retaining the nonzero support."""
    for i, a in terms:
        v = target.get(i, 0) - factor * a
        if v:
            target[i] = v
        else:
            target.pop(i, None)


def cancel_pivot(terms, q, a, b):
    """Positive-scale cancellation by an exact equality.

    Return the remaining numerator, scale, constant shift and pivot gcd.
    The input dictionary belongs to the caller's private reduction.
    """
    g = gcd(a, b)
    a, b = a // g, b // g
    if b < 0:
        a, b = -a, -b
    if b != 1:
        terms = {i: v * b for i, v in terms.items()}
    subtract_terms(terms, q.a, a)
    return terms, b, a * q.lo, g


def eliminate(row_type, r, q, a, b):
    terms, b, shift, g = cancel_pivot(dict(r.a), q, a, b)
    lo = None if r.lo is None else b * r.lo - shift
    hi = None if r.hi is None else b * r.hi - shift
    # Preserve the existing constant-row normalization convention.
    if not any(terms.values()):
        lo = None if lo is None else lo * g
        hi = None if hi is None else hi * g
    return row_type.make(terms, lo, hi)


def reduce_query(a, basis, support, bits, tick):
    """Return (sorted/unsorted immutable terms, constant, positive denominator)
    or None on the original support/bit cap. Budget exceptions propagate.
    The basis has increasing pivot IDs (echelon order), including rejected
    backward reductions. Intermediate rational limits match Fraction exactly.
    """
    p = dict(a)
    c = 0
    d = 1
    last = None
    while True:
        i = min((i for i in p if i in basis and (last is None or i > last)), default=None)
        if i is None:
            return tuple(p.items()), c, d
        last = i
        r = basis[i]
        tick(len(r.a) + len(p))
        p, scale, shift, _ = cancel_pivot(p, r, p[i], r.a[0][1])
        c = c * scale + shift
        d *= scale
        if len(p) > support:
            return None
        # A shared denominator can be wider than every individual reduced
        # denominator. Test the original individual Fraction caps exactly.
        g = gcd(d, c)
        for x in p.values():
            if g == 1:
                break
            g = gcd(g, x)
        if g > 1:
            d //= g
            c //= g
            p = {j: x // g for j, x in p.items()}
        if (
            d.bit_length() > bits
            or abs(c).bit_length() > bits
            or any(abs(x).bit_length() > bits for x in p.values())
        ):
            for x in (*p.values(), c):
                g = gcd(x, d)
                if max((x // g).bit_length(), (d // g).bit_length()) > bits:
                    return None


def other_gcds(terms, column=1):
    """Yield only columns whose complementary coefficient GCD exceeds one.

    Two unit coefficients make every complementary GCD one; one unit means
    only that column can have a nontrivial congruence. General rows retain the
    prefix/suffix algorithm and original column order.
    """
    n = len(terms)
    if n < 2:
        return
    unit = -1
    for k, t in enumerate(terms):
        if abs(t[column]) == 1:
            if unit >= 0:
                return
            unit = k
    if unit >= 0:
        g = 0
        for k, t in enumerate(terms):
            if k != unit:
                g = gcd(g, t[column])
                if g == 1:
                    return
        if g > 1:
            yield unit, g
        return
    pre = [0] * (n + 1)
    suf = [0] * (n + 1)
    for k, t in enumerate(terms):
        pre[k + 1] = gcd(pre[k], t[column])
    for k in range(n - 1, -1, -1):
        suf[k] = gcd(suf[k + 1], terms[k][column])
    for k in range(n):
        g = gcd(pre[k], suf[k + 1])
        if g > 1:
            yield k, g


def activity(terms, domains):
    """Exact interval hull for a sparse affine expression."""
    return part_bounds(box_parts(terms, domains))


def ceildiv(a, b):
    return -((-a) // b)


def comparison_bounds(op, rhs):
    return (
        rhs + int(op == ">") if op in (">=", ">", "==", "!=") else None,
        rhs - int(op == "<") if op in ("<=", "<", "==", "!=") else None,
    )


def isolate(a, lo, hi):
    """Integer solutions of lo <= a*x <= hi, for nonzero signed a."""
    if a > 0:
        return (None if lo is None else ceildiv(lo, a), None if hi is None else hi // a)
    return (None if hi is None else ceildiv(hi, a), None if lo is None else lo // a)


def residual_bounds(lo, hi, total_lo, total_hi, part_lo, part_hi):
    """Necessary interval for a component of a sum, using one activity snapshot."""
    return (
        None if lo is None else lo - (total_hi - part_hi),
        None if hi is None else hi - (total_lo - part_lo),
    )


def box_parts(terms, domains):
    """Independent affine contributions, with their original restriction keys."""
    for i, a in terms:
        d = domains[i]
        yield (i, a), a * (d.lo if a >= 0 else d.hi), a * (d.hi if a >= 0 else d.lo)


def table_columns(members, columns):
    return tuple(members.index(i) for i in columns)


def project_tuple(row, positions):
    return tuple(row[j] for j in positions)


def join_tables(left, right, cap, meter):
    """Bounded natural join of normalized tables. None leaves both intact."""
    xs, a = left
    ys, b = right
    shared = tuple(i for i in ys if i in xs)
    extra = tuple(i for i in ys if i not in xs)
    if not shared or len(xs) + len(extra) > 16:
        return None
    if not meter.charge(len(xs) * len(a) + len(ys) * len(b)):
        return None
    xkey, ykey, tail = (
        table_columns(xs, shared),
        table_columns(ys, shared),
        table_columns(ys, extra),
    )
    index = defaultdict(list)
    for t in b:
        index[project_tuple(t, ykey)].append(project_tuple(t, tail))
    rows = []
    for t in a:
        matches = index.get(project_tuple(t, xkey), ())
        if len(rows) + len(matches) > cap or not meter.charge(
            len(matches) * (len(xs) + len(extra))
        ):
            return None
        rows.extend(t + u for u in matches)
    return xs + extra, tuple(rows)


class Activity:
    """A disjoint cover of a sparse affine form by correlated contributions.

    A group's full support is reserved, even for zero-weight columns.
    Uncovered columns retain their independent interval activity.
    """

    def __init__(self, row):
        self.co = dict(row.a)
        self.used = set()
        self.parts = []

    def remaining(self):
        return ((i, a) for i, a in self.co.items() if i not in self.used)

    def add(self, members, key, lo, hi):
        if not self.used.isdisjoint(members):
            raise ValueError("overlapping activity contributions")
        self.used.update(members)
        self.parts.append((key, lo, hi))

    def complete(self, domains, *, box_first=False):
        box = list(box_parts(self.remaining(), domains))
        return box + self.parts if box_first else self.parts + box

    def correlate(self, members, project):
        if (
            len(set(members)) != len(members)
            or not self.used.isdisjoint(members)
            or sum(i in self.co for i in members) < 2
        ):
            return False
        bounds = project(tuple(self.co.get(i, 0) for i in members))
        self.add(members, None, *(bounds if bounds is not None else (1, 0)))
        return True

    def assignment(self, members, domains, tick, *, counts=()):
        """A capacitated assignment, with optional weighted occurrence columns."""
        group = tuple(members) + tuple(i for _, i, _ in counts)

        def project(weights):
            limits = {v: (d.lo, d.hi) for v, _, d in counts} if counts else None
            costs = {v: a for (v, _, _), a in zip(counts, weights[len(members) :])}
            return assignment_bounds(
                domains, weights[: len(members)], tick, limits=limits, column_cost=costs
            )

        return self.correlate(group, project)

    def certifies(self, row):
        """A domain-independent certificate needs a complete, feasible cover."""
        return (
            self.co.keys() <= self.used
            and all(lo <= hi for _, lo, hi in self.parts)
            and covers_bounds(*part_bounds(self.parts), row.lo, row.hi)
        )

    def tables(self, tables, index, tick, *, restrict=None, proof=None):
        """Project disjoint relations. Proof mode has no domain fallback.

        A complete single-table witness can supersede an earlier partial
        cover. Inference uses only its private normalized explicit tables;
        proof mode also accepts heterogeneous original relation indexes.
        """
        seen = set()
        for i, _ in self.remaining() if proof is None else self.co.items():
            for k in index.get(i, ()):
                tick()
                if k in seen:
                    continue
                seen.add(k)
                members, tuples = tables[k]
                disjoint = self.used.isdisjoint(members)
                if proof is None:
                    if not disjoint or sum(j in self.co for j in members) < 2:
                        continue
                else:
                    tick(len(members))
                    if (
                        not isinstance(tuples, tuple)
                        or not tuples
                        or len(set(members)) != len(members)
                    ):
                        continue
                    whole = self.co.keys() <= set(members)
                    if not disjoint and not whole:
                        continue
                tick(len(members) * (1 + len(tuples)))
                if not tuples:
                    self.add(members, None, 1, 0)
                    break
                weights = tuple(self.co.get(j, 0) for j in members)
                values = [sum(a * v for a, v in zip(weights, t)) for t in tuples]
                lo, hi = min(values), max(values)
                if proof is not None and whole:
                    if covers_bounds(lo, hi, proof.lo, proof.hi):
                        self.parts.clear()
                        self.used.clear()
                        self.add(members, None, lo, hi)
                        return
                    continue
                self.add(
                    members, None if restrict is None else partial(restrict, k, values), lo, hi
                )
                if proof is not None:
                    if self.certifies(proof):
                        return
                    continue
                break


def part_bounds(parts):
    lo = hi = 0
    for _, lower, upper in parts:
        lo += lower
        hi += upper
    return lo, hi


def residuals(row, parts):
    """Necessary restrictions on disjoint contributions from one activity snapshot.

    Keys may identify individual columns or correlated blocks. None indicates
    conflict; otherwise yield only restrictions stronger than the snapshot.
    """
    parts = tuple(parts)
    if any(lo > hi for _, lo, hi in parts):
        return None
    mn, mx = part_bounds(parts)
    if (row.lo is not None and mx < row.lo) or (row.hi is not None and mn > row.hi):
        return None

    def restrictions():
        for key, lo, hi in parts:
            L, U = residual_bounds(row.lo, row.hi, mn, mx, lo, hi)
            if not covers_bounds(lo, hi, L, U):
                yield key, L, U

    return restrictions()


def intersect_bounds(lo, hi, other_lo, other_hi):
    """Intersect intervals with None denoting an absent bound."""
    if other_lo is not None:
        lo = other_lo if lo is None else max(lo, other_lo)
    if other_hi is not None:
        hi = other_hi if hi is None else min(hi, other_hi)
    return lo, hi


def covers_bounds(lo, hi, target_lo, target_hi):
    """Whether an interval entails the requested lower and upper bounds."""
    return (target_lo is None or lo is not None and lo >= target_lo) and (
        target_hi is None or hi is not None and hi <= target_hi
    )


def bounded_equality(row, support, bits):
    return (
        len(row.a) <= support
        and abs(row.lo).bit_length() <= bits
        and all(abs(v).bit_length() <= bits for _, v in row.a)
    )


def reduce_equality(row_type, row, basis, support, bits, tick):
    """Cancel leading pivots in a canonical integer equality.

    Return a residual equation, a nondivisible (inconsistent) row, or None
    on a size cap. The caller decides whether an inconsistency may be
    published; redundancy checks must not mistake it for a zero equation.
    The basis is read-only and can be either an inference or witness basis.
    """
    while row.a:
        i, a = row.a[0]
        q = basis.get(i)
        if q is None:
            break
        tick(len(row.a) + len(q.a))
        row = eliminate(row_type, row, q, a, q.a[0][1])
        if not row.eq:
            return row
        if not bounded_equality(row, support, bits):
            return None
    return row


def learn_equality(row_type, row, basis, support, bits, tick):
    """Reduce against a witness basis, then install a certified nonzero pivot.

    A zero residual is an implication certificate; a nondivisible residual
    is not. Consumers decide what to do with contradictions and size exits.
    """
    row = reduce_equality(row_type, row, basis, support, bits, tick)
    if row is not None and row.eq and row.a:
        if not bounded_equality(row, support, bits):
            return None
        basis[row.a[0][0]] = row
    return row


def linear_congruence(a, rhs, modulus):
    """Exact solutions of a*x == rhs (mod modulus), modulus > 0.

    Return (period, residue), or None if the congruence is inconsistent.
    Period one represents all integers.
    """
    g = gcd(a, modulus)
    if rhs % g:
        return None
    period = modulus // g
    residue = 0 if period == 1 else (rhs // g) * pow(a // g, -1, period) % period
    return period, residue


def align_interval(lo, hi, period, residue):
    """First and last congruent integers in a closed interval.

    An empty intersection is represented by lower > upper.
    """
    return lo + (residue - lo) % period, hi - (hi - residue) % period


def coeff(items):
    if isinstance(items, dict):
        return tuple(sorted(((i, a) for i, a in items.items() if a)))
    return tuple(sorted(combine_terms(items).items()))


def rearrangement_bounds(ordered_coefficients, ordered_values):
    """Exact extrema over all permutations (ignoring per-column holes)."""
    return (
        sum(a * v for a, v in zip(ordered_coefficients, reversed(ordered_values))),
        sum(a * v for a, v in zip(ordered_coefficients, ordered_values)),
    )


def permutation_support(terms, domains, values, rhs, tick):
    """Exact supports for an affine equality over a permutation.

    All columns must use every value in the supplied universe exactly once.
    The rearrangement inequality bounds the residual independently of holes.
    Stop as soon as every domain value has a witness. Budget failure raises;
    a partial search must never be treated as a proof of absent support.
    """
    tick(len(terms) ** 2)
    center = sorted(a for _, a in terms)[len(terms) // 2]
    rhs -= center * sum(values)
    terms = sorted(((i, a - center) for i, a in terms), key=lambda t: -abs(t[1]))
    ids, co = zip(*terms)
    n = len(ids)
    allowed = [set(domains[i].small(n)) for i in ids]
    suffix = [sorted(co[k:]) for k in range(n)]
    supported = [set() for _ in ids]
    path = []

    def visit(k, remaining, target):
        tick(1 + len(remaining))
        if k == n:
            if target == 0:
                tick(n)
                for s, value in zip(supported, path):
                    s.add(value)
            return
        c = suffix[k]
        lo, hi = rearrangement_bounds(c, remaining)
        if not lo <= target <= hi:
            return
        for j, value in enumerate(remaining):
            if value not in allowed[k]:
                continue
            path.append(value)
            visit(k + 1, remaining[:j] + remaining[j + 1 :], target - co[k] * value)
            path.pop()
            if supported == allowed:
                break

    visit(0, tuple(sorted(values)), rhs)
    return zip(ids, supported)


def order_implied(orders, source, target, offset, overlay=None):
    """Native direct/first-eight two-hop implication, with a sparse overlay.

    Entries store lower offsets; overlay values are already at least as
    strong as their committed counterparts. Keep original insertion order.
    """
    overlay = {} if overlay is None else overlay
    old, new = orders.get(source, {}), overlay.get(source, {})
    direct = new.get(target, old.get(target))
    if direct is not None and direct >= offset:
        return True
    neighbors = chain(old, (i for i in new if i not in old)) if new else old
    for mid in islice(neighbors, 8):
        tail = overlay.get(mid, {}).get(target, orders.get(mid, {}).get(target))
        if tail is not None and new.get(mid, old.get(mid)) + tail >= offset:
            return True
    return False


def record_order(orders, source, target, offset):
    row = orders.setdefault(source, {})
    row[target] = max(offset, row.get(target, offset))


def order_mask(orders, edges):
    """Retained-witness selection without mutating committed order facts."""
    overlay = {}
    keep = []
    for e in edges:
        if e is None:
            keep.append(True)
            continue
        source, target, offset = e
        take = not order_implied(orders, source, target, offset, overlay)
        keep.append(take)
        if take:
            record_order(overlay, source, target, offset)
    return tuple(keep)


def components(graph, reverse, excluded=-1):
    """Iterative Kosaraju in topological order, optionally skipping one node."""
    seen = bytearray(len(graph))
    if excluded >= 0:
        seen[excluded] = 1
    finished = []
    for u in range(len(graph)):
        if seen[u]:
            continue
        seen[u] = 1
        stack = [(u, iter(graph[u]))]
        while stack:
            v, edges = stack[-1]
            w = next(edges, None)
            if w is None:
                stack.pop()
                finished.append(v)
            elif not seen[w]:
                seen[w] = 1
                stack.append((w, iter(graph[w])))
    seen = bytearray(len(graph))
    if excluded >= 0:
        seen[excluded] = 1
    result = []
    for u in reversed(finished):
        if seen[u]:
            continue
        group = [u]
        seen[u] = 1
        for v in group:
            for w in reverse[v]:
                if not seen[w]:
                    seen[w] = 1
                    group.append(w)
        result.append(group)
    return result


def difference_edges(row):
    """Canonical difference rows, including both sides of an equality."""
    if len(row.a) == 2 and row.a[0][1] == 1 and row.a[1][1] == -1:
        (x, _), (y, _) = row.a
        if row.hi is not None:
            yield y, x, row.hi
        if row.lo is not None:
            yield x, y, -row.lo


def topo_order(edges, vertices):
    out = defaultdict(list)
    deg = {i: 0 for i in vertices}
    for u, v, w in edges:
        out[u].append((v, w))
        deg[v] += 1
    q = deque(sorted(i for i, d in deg.items() if not d))
    top = []
    while q:
        u = q.popleft()
        top.append(u)
        for v, _ in out[u]:
            deg[v] -= 1
            if not deg[v]:
                q.append(v)
    return (top, out) if len(top) == len(deg) else (None, out)


def distance_bounds(edges, n, src, tick, reverse=False):
    """Bounded Bellman-Ford; None means a reachable negative cycle."""
    if reverse:
        edges = [(v, u, w) for u, v, w in edges]
    d = [None] * n
    d[src] = 0
    for _ in range(n):
        changed = False
        tick(len(edges))
        for u, v, w in edges:
            if d[u] is not None and (d[v] is None or d[v] > d[u] + w):
                d[v] = d[u] + w
                changed = True
        if not changed:
            return d
    return None


def dag_distances(neighbors, distances, order, tick=None, *, rank=None, target=None, reverse=False):
    """Topological relaxation; targeted queries visit only reachable vertices."""
    if target is not None:
        heap = [(rank[order[0]], order[0])]

        def reachable():
            while heap:
                yield heappop(heap)[1]

        order = reachable()
    for u in order:
        if u == target:
            break
        for v, w in neighbors(u):
            if tick is not None:
                tick()
            if target is not None and rank[v] > rank[target]:
                continue
            a, b = (v, u) if reverse else (u, v)
            val = distances[a] + w
            if target is not None and b not in distances:
                heappush(heap, (rank[b], b))
                distances[b] = val
            elif val < distances[b]:
                distances[b] = val
    return distances


class DifferenceGraph:
    """One private snapshot of difference premises and domain bounds.

    The caller selects the premises (hard, or a single assumed branch).
    Only completed distance results are cached, never shared across snapshots.
    """

    def __init__(self, domains, edges, meter):
        self.domains = tuple(domains)
        self.edges = tuple(edges)
        self.meter = meter
        self.arcs = None
        self.cache = ReplayCache(16)

    def distances(self, src, rev=False):
        key = src, rev
        cached = self.cache.replay(key, self.meter)
        if cached is not None:
            return cached[0]
        if self.arcs is None:
            z = len(self.domains)
            self.arcs = self.edges + tuple(
                e for i, d in enumerate(self.domains) for e in ((z, i, d.hi), (i, z, -d.lo))
            )
        start = self.meter.work
        d = distance_bounds(self.arcs, len(self.domains) + 1, src, self.meter.tick, rev)
        if d is not None and (len(self.cache) < 8 or len(d) <= 4096):
            self.cache.save(key, d, self.meter, self.meter.work if len(self.cache) < 8 else start)
        return d

    def restrict(self, hi, neglo):
        if hi is not None and neglo is not None:
            result = [d.intersect(-l, h) for d, l, h in zip(self.domains, neglo, hi)]
            if None not in result:
                return result

    def bounds(self, *, dag_only=False, feasibility_only=False):
        """Use linear-time closure on a DAG, otherwise bounded cyclic queries.

        Return (domains, conflict); (None, False) means the DAG-only path
        was unavailable, not that any premise was disproved.
        """
        n = len(self.domains)
        cost = n + 3 * len(self.edges)
        if self.edges and cost <= self.meter.limit - self.meter.work:
            top, out = topo_order(self.edges, range(n))
            if top is not None:
                self.meter.tick(cost)
                hi = dag_distances(out.__getitem__, [d.hi for d in self.domains], top)
                lo = dag_distances(
                    out.__getitem__, [-d.lo for d in self.domains], reversed(top), reverse=True
                )
                result = self.restrict(hi, lo)
                return result, result is None
        if dag_only:
            return None, False
        hi = self.distances(n)
        result = (
            (None if hi is None else self.domains)
            if feasibility_only
            else (None if hi is None else self.restrict(hi, self.distances(n, True)))
        )
        return result, result is None


def order_window(a, b, c, d, shift):
    """Shape of x<=y+shift: conflict flag, boundary cuts, shared ladder range."""
    if b <= c + shift:
        return False, None, range(0), None
    if a > d + shift:
        return True, None, range(0), None
    return (
        False,
        a - shift if a > c + shift else None,
        range(max(a, c + shift) + 1, min(b, d + shift) + 1),
        d + shift + 1 if b > d + shift else None,
    )


def ladder_implications(window, left, right, shift):
    bad, lower, common, upper = window
    if bad:
        yield ()
        return
    if lower is not None:
        yield (right(lower),)
    for k in common:
        yield (-left(k), right(k - shift))
    if upper is not None:
        yield (-left(upper),)


def filter_domains(domains):
    """Return supported domains, or None if no matching exists."""
    n = len(domains)
    if not n:
        return domains
    first = domains[0]
    if all(domain == first for domain in domains):
        if len(first) < n:
            return None
        return domains
    # Every choice extends greedily when all domains have at least n values.
    if all(len(domain) >= n for domain in domains):
        return domains

    small = [i for i, domain in enumerate(domains) if len(domain) < n]
    if len(small) == n:
        analysis = matching_filter(domains)
        return None if analysis is None else analysis[0]
    # Wide domains can accommodate any matching of the narrow domains.
    analysis = matching_filter([domains[i] for i in small])
    if analysis is None:
        return None
    narrow, required = analysis
    supported = list(domains)
    for i, kept in zip(small, narrow):
        supported[i] = kept
    required = set(required)
    if required:
        for i, domain in enumerate(domains):
            if len(domain) >= n and any(value in domain for value in required):
                kept = [value for value in domain if value not in required]
                if len(kept) != len(domain):
                    supported[i] = kept
    return supported


@dataclass(frozen=True, slots=True)
class Cardinality:
    """Count columns trail the item columns; otherwise values are exceptions."""

    values: tuple
    counted: bool = True
    closed: bool = True

    def __len__(self):
        return len(self.values)


@dataclass(frozen=True, slots=True)
class Language:
    """A layered labelled graph with accepting boundary."""

    layers: tuple
    start: object
    accepting: frozenset

    def __len__(self):
        return sum(map(len, self.layers))


def live_layers(layers, accepting):
    """Backward projection of an already forward-reachable layered graph."""
    live = accepting
    result = []
    for layer in reversed(layers):
        edges = tuple((a, v, b) for a, v, b in layer if b in live)
        if not edges:
            return None
        result.append(edges)
        live = {a for a, _, _ in edges}
    return tuple(reversed(result))


def language_support(language, domains, tick):
    frontier = {language.start}
    layers = []
    for d, layer in zip(domains, language.layers):
        tick(1 + len(layer) * (1 + len(d.vals or ())))
        edges = tuple((a, v, b) for a, v, b in layer if a in frontier and d.contains(v))
        if not edges:
            return None
        layers.append(edges)
        frontier = {b for _, _, b in edges}
    tick(sum(map(len, layers)))
    live = live_layers(layers, language.accepting)
    return None if live is None else tuple({v for _, v, _ in layer} for layer in live)


def language_bounds(language, weights, tick, domains=None):
    """Min/max weighted activity along accepting paths, without enumeration."""
    frontier = {language.start: (0, 0)}
    for k, (a, layer) in enumerate(zip(weights, language.layers)):
        d = None if domains is None else domains[k]
        tick(1 + len(layer) * (1 + len(d.vals or ()) if d is not None else 1))
        next_bounds = {}
        for u, v, w in layer:
            if u not in frontier or d is not None and not d.contains(v):
                continue
            lo, hi = frontier[u]
            lo, hi = lo + a * v, hi + a * v
            l, h = next_bounds.get(w, (lo, hi))
            next_bounds[w] = min(l, lo), max(h, hi)
        frontier = next_bounds
    accepted = [frontier[k] for k in language.accepting if k in frontier]
    return (min(l for l, _ in accepted), max(h for _, h in accepted)) if accepted else None


def occurrence_limits(values, ranges, n):
    """Unit allocation column capacities, including the uncounted escape."""
    lower, upper = {None: 0}, {None: n}
    for v, (lo, hi) in zip(values, ranges):
        lower[v], upper[v] = max(0, lo), min(n, hi)
        if lower[v] > upper[v]:
            return None
    return lower, upper


def load_bounds(rows):
    """Mandatory and possible unit load of each allocation column."""
    forced, possible = defaultdict(int), defaultdict(int)
    for row in rows:
        for v in row:
            possible[v] += 1
        if len(row) == 1:
            forced[row[0]] += 1
    return forced, possible


def allocation_support(rows, lower, upper, budget=None):
    """Shared exact allocation support, with optional presolve allowance."""
    if budget is not None:
        budget.tick((len(rows) + 8) * sum(map(len, rows)) + len(upper))
    result = matching_filter(rows, upper, lower if any(lower.values()) else None)
    return None if result is None else result[0]


def cardinality_support(spec, domains, counts, budget):
    """Capacitated matching is a relaxation when owners or counts alias."""
    n = len(domains)
    if spec.counted:
        limits = occurrence_limits(spec.values, ((d.lo, d.hi) for d in counts), n)
        if limits is None:
            return None
        lower, upper = limits
        values = set(spec.values)
        rows = [
            tuple(
                dict.fromkeys(
                    v if v in values else None for v in d if not spec.closed or v in values
                )
            )
            for d in domains
        ]
        supports = allocation_support(rows, lower, upper, budget)
        if supports is None:
            return None
        forced, possible = load_bounds(supports)
        bounds = tuple((forced[v], possible[v]) for v in spec.values)
        supports = [
            tuple(v for v in d if (v if v in values else None) in kept)
            for d, kept in zip(domains, map(set, supports))
        ]
        return supports, bounds
    exceptions = set(spec.values)
    upper = {v: n if v in exceptions else 1 for d in domains for v in d}
    supports = allocation_support(domains, {}, upper, budget)
    return None if supports is None else (supports, ())


def matching_filter(domains, capacities=None, minimum=None):
    n = len(domains)
    values = tuple(dict.fromkeys(value for domain in domains for value in domain))
    indices = {value: i for i, value in enumerate(values)}
    rows = [[indices[value] for value in domain] for domain in domains]
    limits = [1] * len(values) if capacities is None else [capacities[v] for v in values]
    owners = [[] for _ in values]
    match = [-1] * n

    def augment(start, cap):
        queue = deque([start])
        via = {}
        end = -1
        while queue and end < 0:
            x = queue.popleft()
            for value in rows[x]:
                if value in via:
                    continue
                via[value] = x
                if len(owners[value]) < cap[value]:
                    end = value
                    break
                queue.extend(owners[value])
        if end < 0:
            return False
        while end >= 0:
            x = via[end]
            previous = match[x]
            match[x] = end
            if previous >= 0:
                owners[previous].remove(x)
            owners[end].append(x)
            end = previous
        return True

    if minimum is not None:
        # Fill mandatory slots first. Later augmentations preserve their loads.
        lower = [minimum[v] for v in values]
        remaining = sum(minimum.values())
        for i in range(n):
            if remaining == 0:
                break
            if augment(i, lower):
                remaining -= 1
        if remaining:
            return None
    for start in range(n):
        if match[start] < 0 and not augment(start, limits):
            return None

    graph = [[] for _ in range(n + len(values))]
    reverse = [[] for _ in graph]
    for x, row in enumerate(rows):
        for value in row:
            a, b = (n + value, x) if match[x] == value else (x, n + value)
            graph[a].append(b)
            reverse[b].append(a)

    # Alternating paths to spare values and alternating cycles preserve support.
    reachable = {n + value for value, xs in enumerate(owners) if len(xs) < limits[value]}
    if minimum is not None:
        # A spare slot can exchange load only with a column above its minimum.
        sink = len(graph)
        graph.append([])
        reverse.append([])
        for node in reachable:
            graph[node].append(sink)
            reverse[sink].append(node)
        for v, xs in enumerate(owners):
            if len(xs) > lower[v]:
                graph[sink].append(n + v)
                reverse[n + v].append(sink)
        reachable.clear()
    stack = list(reachable)
    while stack:
        for node in reverse[stack.pop()]:
            if node not in reachable:
                reachable.add(node)
                stack.append(node)

    component = [-1] * len(graph)
    for k, group in enumerate(components(graph, reverse)):
        for v in group:
            component[v] = k

    supported = []
    for x, row in enumerate(rows):
        kept = [
            values[v]
            for v in row
            if match[x] == v or n + v in reachable or component[x] == component[n + v]
        ]
        supported.append(domains[x] if len(kept) == len(row) else kept)
    if minimum is not None:
        return supported, None
    required = {value for i, value in enumerate(values) if n + i not in reachable}
    return supported, required


def assignment_bounds(domains, weights, tick, *, limits=None, column_cost=None):
    """Weighted assignments with unit or bounded column multiplicities.

    Mandatory slots must be filled by real items. Dummy items can occupy
    only optional slots. Their cost is zero, so both extrema use the same
    rectangular Hungarian kernel. Count costs are paid per real selection.
    Caller bounds the expanded slot count; None denotes infeasibility.
    """
    n = len(domains)
    column_cost = column_cost or {}
    if limits is None:
        values = sorted(set().union(*domains))
        m = len(values)
        if n > m:
            return None
        if not column_cost and all(d == domains[0] for d in domains):
            tick(n + m)
            return rearrangement_bounds(sorted(list(weights) + [0] * (m - n)), values)
        mandatory = set()
    else:
        values, mandatory = [], set()
        for v, (lo, hi) in limits.items():
            lo, hi = max(0, lo), min(n, hi)
            if lo > hi:
                return None
            mandatory.update(range(len(values), len(values) + lo))
            values.extend([v] * hi)
        m = len(values)
        if not len(mandatory) <= n <= m:
            return None
        if n == m and all(set(values) <= set(d) for d in domains):
            tick(n + m)
            lo, hi = rearrangement_bounds(sorted(weights), sorted(values))
            offset = sum(column_cost.get(v, 0) for v in values)
            return lo + offset, hi + offset
    # Lower quotas require a square completion by zero-cost dummy items.
    size = m if mandatory else n
    tick(2 * size * m * (size + 1))
    matrix = [
        [a * v + column_cost.get(v, 0) if v in row else None for v in values]
        for a, row in zip(weights, map(set, domains))
    ]
    if mandatory:
        matrix.extend([[None if j in mandatory else 0 for j in range(m)] for _ in range(m - n)])
    return assignment_extrema(matrix)


def assignment_extrema(matrix):
    """Exact minimum and maximum of an integer cost matrix; None forbids an edge."""
    n = len(matrix)
    if not n:
        return 0, 0
    m = len(matrix[0])
    scale = max((abs(c) for row in matrix for c in row if c is not None), default=0)
    penalty = (2 * n + 1) * scale + 1

    def minimum(sign):
        u, v = [0] * (n + 1), [0] * (m + 1)
        p, way = [0] * (m + 1), [0] * (m + 1)
        cost = [[penalty if c is None else sign * c for c in row] for row in matrix]
        for i in range(1, n + 1):
            p[0] = i
            j = 0
            dist, used = [None] * (m + 1), [False] * (m + 1)
            while True:
                used[j] = True
                a = p[j]
                delta = next_j = None
                for k in range(1, m + 1):
                    if used[k]:
                        continue
                    d = cost[a - 1][k - 1] - u[a] - v[k]
                    if dist[k] is None or d < dist[k]:
                        dist[k], way[k] = d, j
                    if delta is None or dist[k] < delta:
                        delta, next_j = dist[k], k
                for k in range(m + 1):
                    if used[k]:
                        u[p[k]] += delta
                        v[k] -= delta
                    elif dist[k] is not None:
                        dist[k] -= delta
                j = next_j
                if not p[j]:
                    break
            while j:
                k = way[j]
                p[j] = p[k]
                j = k
        if any(matrix[p[j] - 1][j - 1] is None for j in range(1, m + 1) if p[j]):
            return None
        return -v[0]

    lo = minimum(1)
    return None if lo is None else (lo, -minimum(-1))

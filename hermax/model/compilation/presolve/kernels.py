"""Exact arithmetic kernels. No solver or compiled dependency.

These helpers preserve the reference pivot order, per-rational coefficient
caps, and abstract work accounting; they do not choose new deduction rules.
"""

from math import gcd
from collections import deque
from itertools import chain, islice


class Exhausted(Exception):
    pass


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


def eliminate(row_type, r, q, a, b):
    # Positive scaling preserves inequalities as well as equalities.
    g = gcd(a, b)
    a, b = a // g, b // g
    if b < 0:
        a, b = -a, -b
    terms = {i: v*b for i, v in r.a}
    for i, v in q.a:
        terms[i] = terms.get(i, 0) - v*a
    shift = a*q.lo
    lo = None if r.lo is None else b*r.lo-shift
    hi = None if r.hi is None else b*r.hi-shift
    # Preserve the existing constant-row normalization convention.
    if not any(terms.values()):
        lo = None if lo is None else lo*g
        hi = None if hi is None else hi*g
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
        b = r.a[0][1]
        v = p[i]
        g = gcd(v, b)
        scale = b // g
        v //= g
        if scale != 1:
            p = {j: x * scale for j, x in p.items()}
            c *= scale
            d *= scale
        c += v * r.lo
        for j, x in r.a:
            z = p.get(j, 0) - v * x
            if z:
                p[j] = z
            else:
                p.pop(j, None)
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
    return (rhs + int(op == ">") if op in (">=", ">", "==", "!=") else None,
            rhs - int(op == "<") if op in ("<=", "<", "==", "!=") else None)


def isolate(a, lo, hi):
    """Integer solutions of lo <= a*x <= hi, for nonzero signed a."""
    if a > 0:
        return (None if lo is None else ceildiv(lo, a),
                None if hi is None else hi // a)
    return (None if hi is None else ceildiv(hi, a),
            None if lo is None else lo // a)


def residual_bounds(lo, hi, total_lo, total_hi, part_lo, part_hi):
    """Necessary interval for a component of a sum, using one activity snapshot."""
    return (None if lo is None else lo - (total_hi - part_hi),
            None if hi is None else hi - (total_lo - part_lo))


def box_parts(terms, domains):
    """Independent affine contributions, with their original restriction keys."""
    for i, a in terms:
        d = domains[i]
        yield (i, a), a*(d.lo if a >= 0 else d.hi), a*(d.hi if a >= 0 else d.lo)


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
    return (len(row.a) <= support and abs(row.lo).bit_length() <= bits
            and all(abs(v).bit_length() <= bits for _, v in row.a))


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
    z = {}
    for i, a in items:
        z[i] = z.get(i, 0) + a
    return tuple(sorted(((i, a) for i, a in z.items() if a)))


def rearrangement_bounds(ordered_coefficients, ordered_values):
    """Exact extrema over all permutations (ignoring per-column holes)."""
    return (sum(a*v for a, v in zip(ordered_coefficients, reversed(ordered_values))),
            sum(a*v for a, v in zip(ordered_coefficients, ordered_values)))


def permutation_support(terms, domains, values, rhs, tick):
    """Exact supports for an affine equality over a permutation.

    All columns must use every value in the supplied universe exactly once.
    The rearrangement inequality bounds the residual independently of holes.
    Stop as soon as every domain value has a witness. Budget failure raises;
    a partial search must never be treated as a proof of absent support.
    """
    tick(len(terms)**2)
    center = sorted(a for _, a in terms)[len(terms)//2]
    rhs -= center * sum(values)
    terms = sorted(((i, a-center) for i, a in terms), key=lambda t: -abs(t[1]))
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
            visit(k+1, remaining[:j] + remaining[j+1:], target-co[k]*value)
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

    order, seen = [], set()
    for node in range(len(graph)):
        if node in seen:
            continue
        seen.add(node)
        stack = [(node, iter(graph[node]))]
        while stack:
            node, edges = stack[-1]
            child = next(edges, None)
            if child is None:
                order.append(node)
                stack.pop()
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(graph[child])))

    component = [-1] * len(graph)
    for root in reversed(order):
        if component[root] >= 0:
            continue
        component[root] = root
        stack = [root]
        while stack:
            for child in reverse[stack.pop()]:
                if component[child] < 0:
                    component[child] = root
                    stack.append(child)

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



def assignment_bounds(domains, weights, tick):
    """Exact weighted injective-assignment bounds, with forbidden edges.

    Rectangular Hungarian algorithm. A dominating finite penalty makes
    forbidden assignments detectable without floating point arithmetic.
    None means no matching. Budget exhaustion never returns a partial bound.
    """
    values = sorted(set().union(*domains))
    n, m = len(domains), len(values)
    if n > m:
        return None
    if all(d == domains[0] for d in domains):
        tick(n+m)
        return rearrangement_bounds(sorted(list(weights) + [0]*(m-n)), values)
    tick(2*n*m*(n+1))
    allowed = [set(d) for d in domains]
    scale = max((abs(a*v) for a in weights for v in values), default=0)
    penalty = (2*n+1)*scale+1

    def minimum(sign):
        u, v = [0]*(n+1), [0]*(m+1)
        p, way = [0]*(m+1), [0]*(m+1)
        cost = [[sign*a*x if x in row else penalty for x in values]
                for a, row in zip(weights, allowed)]
        for i in range(1, n+1):
            p[0] = i
            j = 0
            dist, used = [None]*(m+1), [False]*(m+1)
            while True:
                used[j] = True
                a = p[j]
                delta = next_j = None
                for k in range(1, m+1):
                    if used[k]:
                        continue
                    d = cost[a-1][k-1]-u[a]-v[k]
                    if dist[k] is None or d < dist[k]:
                        dist[k], way[k] = d, j
                    if delta is None or dist[k] < delta:
                        delta, next_j = dist[k], k
                for k in range(m+1):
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
        if any(values[j-1] not in allowed[p[j]-1] for j in range(1, m+1) if p[j]):
            return None
        return -v[0]

    lo = minimum(1)
    return None if lo is None else (lo, -minimum(-1))

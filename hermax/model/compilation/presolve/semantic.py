"""Exact interpretation of existing arithmetic representations, without SAT allocation.

Predicate metadata must be supplied by the existing variable encoder, never guessed
from names or clauses. All IDs here are semantic IDs, except Predicate.dim.
"""

from dataclasses import dataclass
from collections import defaultdict, Counter
from bisect import bisect_left
from math import gcd
from functools import reduce
from .engine import Row, Domain
from .kernels import Budget, Cardinality, isolate


@dataclass(frozen=True, slots=True)
class Predicate:
    owner: int
    kind: str  # 'ge' or 'eq'
    value: int
    dim: int  # signed DIMACS literal for the exact predicate


class Representations(Budget):
    def __init__(self, facts, *, cap=256, work=250_000):
        self.facts = facts
        self.cap = cap
        super().__init__(work)
        self.functions = {}
        self.partitions = set()
        self.stats = Counter()

    def charge(self, n):
        if super().charge(n):
            return True
        self.stats["metadata_cap"] += 1
        return False

    def reset_budget(self):
        self.work = 0

    def function(self, owner, terms, linear=0):
        """Sum of exact unary predicates on one owner, plus linear*x.

        Canonicalize additive constants separately. Equivalent functions (including
        different syntactic forms) share a virtual analysis atom. No CNF emitted.
        Returns (atom or None, multiplier, constant), or None on work/size cap.
        """
        d = self.facts.declared[owner]
        vals = d.small(self.cap)
        if vals is None or not self.charge(len(vals) + 4 * len(terms)):
            return None
        v = evaluate_function(vals, terms, linear)
        base = v[0]
        diff = tuple(y - base for y in v)
        if not any(diff):
            return None, 0, base
        if len(vals) > 1:
            dx = vals[1] - vals[0]
            dy = diff[1]
            if dy % dx == 0 and all(y == dy // dx * (x - vals[0]) for x, y in zip(vals, diff)):
                slope = dy // dx
                return owner, slope, base - slope * vals[0]
        # Sign/scale invariance is essential when the same term occurs on opposite
        # sides of different equalities. Keep the multiplier outside the atom.
        g = reduce(gcd, (abs(y) for y in diff))
        g *= 1 if next(y for y in diff if y) > 0 else -1
        normalized = tuple(y // g for y in diff)
        key = (owner, normalized)
        if key not in self.functions:
            i = self.facts.atom(Domain.finite(normalized))
            self.functions[key] = i
            self.facts.record_table(owner, i, zip(vals, normalized))
            self.stats["virtual_functions"] += 1
        return self.functions[key], g, base

    def partition(self, owner, values_to_atoms):
        """Only a complete family of existing exact equality predicates, no new SAT IDs.
        Atoms are for *positive* DIMACS IDs; sign tells whether the equality is negated.
        Register sum(I_v)=1 and x=sum(v*I_v). No assertion about a particular indicator.
        """
        vals = self.facts.declared[owner].small(self.cap)
        if vals is None or set(values_to_atoms) != set(vals):
            return False
        if owner in self.partitions:
            return True
        if not self.charge(4 * len(vals)):
            return False
        # When signed literals alias the same atom, aggregate by Row.make.
        one = []
        moment = [(owner, 1)]
        c1 = 0
        c2 = 0
        for v in vals:
            i, s = values_to_atoms[v]
            if s not in (-1, 1):
                raise ValueError("invalid sign")
            one.append((i, s))
            moment.append((i, -v * s))
            if s < 0:
                c1 += 1
                c2 += v
            self.facts.record_internal(i)
        self.facts.record_committed(Row.make(one, 1 - c1, 1 - c1))
        self.facts.record_committed(Row.make(moment, c2, c2))
        self.partitions.add(owner)
        self.stats["partitions"] += 1
        return True


def bounded_selection(weights, lo, hi):
    """Extrema of selecting between lo and hi independent signed weights."""
    ws = sorted(weights)
    lo, hi = max(0, lo), min(len(ws), hi)
    if lo > hi:
        return None
    nneg = sum(w < 0 for w in ws)
    npos = sum(w > 0 for w in ws)
    return sum(ws[: max(lo, min(hi, nneg))]), sum(ws[len(ws) - max(lo, min(hi, npos)) :])


def occurrence_activity(entries, relations, families, declared, domains, narrowed, meter):
    """Use exact occurrence metadata and existing predicate identities.

    Only narrow an outside column; retain every original assertion. A cap
    exit leaves all completed bounds valid. The selection problem relaxes
    other columns of the GCC, so its extrema are safe even with correlations.
    """

    channels = defaultdict(list)

    def domain(i):
        return narrowed.get(i, domains[i])

    for xs, spec in relations:
        if not isinstance(spec, Cardinality) or not spec.counted or not spec.values:
            continue
        items, counts = xs[: -len(spec.values)], xs[-len(spec.values) :]
        if not meter.charge(1 + len(xs) + len(items) * len(counts)):
            break
        if len(set(xs)) != len(xs):
            continue
        # All counted columns consume one occurrence per item. For a closed
        # GCC the sum is exact; an open GCC only provides an upper bound.
        # Compute residual count bounds locally, even if the general engine
        # did not reach the conservation row within its work allowance.
        ds = [domain(c).intersect(0, len(items)) for c in counts]
        if any(d is None for d in ds):
            return False
        total_lo, total_hi = sum(d.lo for d in ds), sum(d.hi for d in ds)
        for c, d in zip(counts, ds):
            nd = d.intersect(
                len(items) - total_hi + d.hi if spec.closed else None, len(items) - total_lo + d.lo
            )
            if nd is None:
                return False
            if nd != domain(c):
                narrowed[c] = nd
        for v, c in zip(spec.values, counts):
            terms = []
            fixed = 0
            for i in items:
                d = declared[i]
                if not d.contains(v):
                    continue
                if d.size == 1:
                    fixed += 1
                    continue
                got = families.get(i, {}).get(v)
                if got is None:
                    break
                terms.append((i, *got))
            else:
                ids = frozenset(b for _, b, _ in terms)
                if len(ids) == len(terms) >= 2:
                    channels[ids].append((v, c, tuple(terms), fixed))
    if not channels:
        return True

    for e in entries:
        r = e.row
        if not meter.charge(1 + len(r.a)):
            return True
        if not e.hard or not r.eq or len(r.a) < 3:
            continue
        co = dict(r.a)
        ids = frozenset(i for i in co if declared[i].lo == 0 and declared[i].hi == 1)
        for v, c, terms, fixed in channels.get(ids, ()):
            other = co.keys() - ids
            if len(other) != 1:
                continue
            z = next(iter(other))
            if z == c or z in {i for i, _, _ in terms}:
                continue
            if not meter.charge(len(terms) * (1 + len(terms).bit_length())):
                return True
            base = 0
            weights = []
            mandatory = fixed
            for i, b, sign in terms:
                w = co[b]
                if sign < 0:
                    base += w
                    w = -w
                d = domain(i)
                if d.size == 1 and d.lo == v:
                    mandatory += 1
                    base += w
                elif d.contains(v):
                    weights.append(w)
            cd = domain(c)
            bounds = bounded_selection(weights, cd.lo - mandatory, cd.hi - mandatory)
            if bounds is None:
                return False
            lo, hi = bounds
            d = domain(z)
            new = d.intersect(*isolate(co[z], r.lo - base - hi, r.lo - base - lo))
            if new is None:
                return False
            if new != d:
                narrowed[z] = new
    return True


def equality_bounds(terms, domain):
    """Activity of a weighted sum of exact equality indicators of one owner.

    Unlisted values contribute zero. This sparse calculation needs neither
    a table nor a scan of the owner's entire integer range.
    """
    points = defaultdict(int)
    for weight, p in terms:
        if p.kind != "eq":
            return None
        if domain.contains(p.value):
            points[p.value] += weight
    values = points.values()
    lo, hi = min(values, default=0), max(values, default=0)
    if len(points) < domain.size:
        lo, hi = min(lo, 0), max(hi, 0)
    return lo, hi


def evaluate_function(values, terms, linear=0):
    # Events rather than evaluating every predicate at every domain value.
    # Equality indicators contribute on a single point; step functions persist.
    changes = defaultdict(int)
    points = defaultdict(int)
    for a, p in terms:
        if p.kind == "ge":
            changes[p.value] += a
        else:
            points[p.value] += a
    events = sorted(changes.items())
    j = 0
    active = 0
    out = []
    for x in values:
        while j < len(events) and events[j][0] <= x:
            active += events[j][1]
            j += 1
        out.append(linear * x + active + points[x])
    return tuple(out)


def compact_function(values, terms, linear=0):
    """Cofactor a univariate weighted expression on an explicitly enforced domain.
    Reuses only existing predicates. Returns (constant, [(weight,signed literal)]).
    If a required transition lacks an existing cut, return None. No new definitions.
    """
    values = tuple(values)
    if not values:
        return None
    f = evaluate_function(values, terms, linear)
    base = f[0]
    out = []
    cuts = sorted((p.value, p.dim) for _, p in terms if p.kind == "ge")
    for i in range(1, len(values)):
        delta = f[i] - f[i - 1]
        if not delta:
            continue
        idx = bisect_left(cuts, (values[i - 1] + 1, -float("inf")))
        if idx == len(cuts) or cuts[idx][0] > values[i]:
            return None
        out.append((delta, cuts[idx][1]))
    return base, tuple(out)


def forbidden_runs(declared, allowed):
    """Bounded explicit support, coalesced forbidden gaps."""
    if allowed.vals is None:
        if declared.lo < allowed.lo:
            yield declared.lo, allowed.lo - 1
        if allowed.hi < declared.hi:
            yield allowed.hi + 1, declared.hi
        return
    start = declared.lo
    for v in allowed.vals:
        if not declared.lo <= v <= declared.hi:
            raise ValueError("domain not contained")
        if start < v:
            yield start, v - 1
        start = v + 1
    if start <= declared.hi:
        yield start, declared.hi

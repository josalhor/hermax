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


@dataclass(frozen=True, slots=True)
class Predicate:
    owner: int
    kind: str  # 'ge' or 'eq'
    value: int
    dim: int  # signed DIMACS literal for the exact predicate

    def value_at(self, x):
        return int(x >= self.value) if self.kind == "ge" else int(x == self.value)


class Representations:
    def __init__(self, facts, *, cap=256, work=250_000):
        self.facts = facts
        self.cap = cap
        self.limit = work
        self.work = 0
        self.functions = {}
        self.partitions = set()
        self.predicates = {}
        self.stats = Counter()

    def charge(self, n):
        if self.work + n > self.limit:
            self.stats["metadata_cap"] += 1
            return False
        self.work += n
        return True

    def reset_budget(self):
        self.work = 0

    def predicate(self, p):
        if p.kind not in ("ge", "eq") or p.dim == 0:
            raise ValueError("invalid predicate")
        key = p.dim
        old = self.predicates.get(key)
        if old is not None and old != p:
            return False  # aliases can still be interpreted by caller
        self.predicates[key] = p
        return True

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
        vals = None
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


def binary_forbid_interval(bits, lb, lo, hi):
    """Forbid a contiguous interval of offset-binary assignments using disjoint
    aligned power-of-two blocks. O(bit width) clauses, no auxiliary allocations.
    Existing primary representation already forbids unused padded values.
    """
    a, b = lo - lb, hi - lb
    if a < 0 or b >= 1 << len(bits) or a > b:
        raise ValueError("invalid interval")
    while a <= b:
        remaining = b - a + 1
        k = min((a & -a).bit_length() - 1 if a else len(bits), remaining.bit_length() - 1)
        yield tuple(-bits[j] if a & (1 << j) else bits[j] for j in range(k, len(bits)))
        a += 1 << k


def order_forbid_interval(ladder, lo, hi):
    """Negate [x>=lo] AND [x<hi+1] over existing order cuts."""
    c = []
    if lo > ladder.lb:
        c.append(-ladder.threshold(lo))
    if hi < ladder.ub:
        c.append(ladder.threshold(hi + 1))
    return tuple(c)

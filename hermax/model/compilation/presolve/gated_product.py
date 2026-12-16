"""Inverse bounds for exact sums of gated copies.

Only hard rows and complete complementary definitions are premises. A caller
may supply an explicit cutoff in a temporary batch, but the result then has
the same scope as that cutoff. This routine never mutates the fact database.
"""
from collections import ChainMap, defaultdict
from math import gcd

from .engine import Row, Exhausted
from .affine_batch import prepare_batch
from .kernels import covers_bounds, intersect_bounds


class ProductIndex:
    """Batch-local structural index; never stores scoped numerical bounds.

    The batch is append-only. A completed prefix can be reused when other
    deductions add rows or a query temporarily restricts a flag expression.
    """
    def __init__(self, batch, domains, integers, booleans):
        self.batch = batch
        self.domains = domains
        self.integers = integers
        self.booleans = booleans
        self.mapping = None
        self.layouts = []
        self.products = []
        self.relevant = defaultdict(int)
        self.cursor = 0

    def refresh(self, work):
        used = 0

        def tick(n):
            nonlocal used
            if used + n > work:
                raise Exhausted
            used += n

        def nonnegative(i):
            return i in self.integers and self.domains[i].lo >= 0

        try:
            if self.mapping is None:
                mapping = {}
                for source, target, (g, active) in self.batch.copies:
                    tick(1)
                    if nonnegative(source) and nonnegative(target):
                        mapping.setdefault(target, (source, g, active))
                self.mapping = mapping
            while self.cursor < len(self.batch.hard):
                r = self.batch.hard[self.cursor]
                tick(3 * len(r.a) + 2)
                layout = (r.eq and r.lo > 0 and 2 <= len(r.a) <= 32
                          and all(a == 1 and nonnegative(i) for i, a in r.a))
                ints = [(i, a) for i, a in r.a if i in self.integers]
                specs = []
                relevant = None
                if ints and all(nonnegative(i) for i, _ in ints):
                    sign = 1 if ints[0][1] > 0 else -1
                    upper = r.hi if sign > 0 else None if r.lo is None else -r.lo
                    if upper is not None and all(sign*a > 0 for _, a in ints):
                        flags = [(i, -sign*a) for i, a in r.a if i not in self.integers]
                        if all(i in self.booleans for i, _ in flags):
                            flag = None
                            if flags:
                                form = Row.make(flags).a
                                positive = flags[0][1] > 0
                                flag = (form, positive, gcd(*(a for _, a in flags)))
                                if 2 <= len(flags) <= 64 and any(abs(a) > 1 for _, a in form):
                                    relevant = (form, positive)
                            groups = defaultdict(lambda: defaultdict(int))
                            for i, a in ints:
                                if i in self.mapping:
                                    source, g, active = self.mapping[i]
                                    groups[source][g, active] += sign*a
                            for source, weights in groups.items():
                                tick(len(weights) + 1)
                                n = len(weights)
                                if not 2 <= n <= 16 or len({g for g, _ in weights}) != n:
                                    continue
                                # Compact binary signatures only: keep encoding cost controlled.
                                if sorted(weights.values()) != [1 << b for b in range(n)]:
                                    continue
                                sig = tuple(sorted((g, active, a) for (g, active), a in weights.items()))
                                specs.append((source, sig, upper, flag))
                # Publish a whole row only after the work charge succeeds.
                if layout:
                    self.layouts.append(r)
                self.products.extend(specs)
                if relevant is not None:
                    self.relevant[relevant] += 1
                self.cursor += 1
        except Exhausted:
            return False, used
        return True, used


def _inverse(index, *, work, cap, cutoff=None):
    """Evaluate the same structural product constraints under one range view."""
    known = ChainMap({}, index.batch.ranges)
    if cutoff is not None:
        known[cutoff.a] = intersect_bounds(*known.get(cutoff.a, (None, None)), cutoff.lo, cutoff.hi)
    domains = index.domains
    used = 0
    out = []

    def tick(n):
        nonlocal used
        if used + n > work:
            raise Exhausted
        used += n

    try:
        bounds = defaultdict(dict)
        for source, sig, upper, flag in index.products:
            tick(1 + len(sig))
            if flag is not None:
                form, positive, scale = flag
                lo, hi = known.get(form, (None, None))
                ceiling = hi if positive else None if lo is None else -lo
                if ceiling is None:
                    continue
                upper += scale * ceiling
            if upper < 0:
                continue
            old = bounds[source].get(sig)
            bounds[source][sig] = upper if old is None else min(old, upper)
        for layout in index.layouts:
            sources = [i for i, _ in layout.a]
            tick(len(sources))
            if not all(i in bounds for i in sources):
                continue
            first = min(sources, key=lambda i: len(bounds[i]))
            for sig in sorted(bounds[first]):
                tick(len(sources) + len(sig))
                if not all(sig in bounds[i] for i in sources):
                    continue
                terms = [(g, a if active else -a) for g, active, a in sig]
                constant = sum(a for _, active, a in sig if not active)
                # production=0 always survives this particular relaxation.
                lo, hi = 0, sum(a for _, _, a in sig)
                limits = [(domains[i].hi, bounds[i][sig]) for i in sources]
                while lo < hi:
                    tick(len(limits))
                    p = (lo + hi + 1) // 2
                    if sum(min(ub, upper // p) for ub, upper in limits) >= layout.lo:
                        lo = p
                    else:
                        hi = p - 1
                if lo == sum(a for _, _, a in sig):
                    continue
                candidate = Row.make(terms, hi=lo - constant)
                old_lo, old_hi = known.get(candidate.a, (None, None))
                if covers_bounds(old_lo, old_hi, candidate.lo, candidate.hi):
                    continue
                out.append((candidate, "gated_product_upper"))
                known[candidate.a] = intersect_bounds(
                    old_lo, old_hi, candidate.lo, candidate.hi,
                )
                if len(out) >= cap:
                    return tuple(out), used
    except Exhausted:
        pass
    return tuple(out), used


def inverse_product_bounds(entries, domains, integers, booleans, *, work=30000, cap=8,
                           _cutoff=None, _index=None):
    """Bound a common weighted gate sum using nonnegative product capacities."""
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None or not batch.copies:
        return (), used
    index = _index if _index is not None else ProductIndex(batch, domains, integers, booleans)
    complete, spent = index.refresh(work - used)
    used += spent
    if not complete or not index.layouts:
        return (), used
    inferred, spent = _inverse(index, work=work-used, cap=cap, cutoff=_cutoff)
    return inferred, used + spent


def conditional_product_bounds(entries, domains, integers, booleans, *,
                               work=30000, cap=8, _index=None):
    """Try one scoped cutoff using the same structural product index."""
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None or not batch.copies:
        return (), used
    index = _index if _index is not None else ProductIndex(batch, domains, integers, booleans)
    complete, spent = index.refresh(work - used)
    used += spent
    if not complete or not index.layouts or not index.products:
        return (), used
    known = batch.ranges
    # At most one scope, shared by every resulting production cut. Pick
    # the form that covers the most printed-quantity constraints.
    for (form, positive), _ in sorted(index.relevant.items(), key=lambda item: (-item[1], item[0])):
        if used + len(form) + 1 > work:
            break
        used += len(form) + 1
        lo, hi = known.get(form, (None, None))
        if lo is not None and hi is not None and lo >= hi:
            continue
        if positive:
            if lo is None or lo <= sum(min(a*domains[i].lo, a*domains[i].hi)
                                      for i, a in form):
                continue
            cutoff = Row(form, hi=lo)
        else:
            if hi is None or hi >= sum(max(a*domains[i].lo, a*domains[i].hi)
                                      for i, a in form):
                continue
            cutoff = Row(form, lo=hi)
        inferred, spent = _inverse(index, work=work-used, cap=cap, cutoff=cutoff)
        used += spent
        return (((cutoff, tuple(r for r, _ in inferred)),) if inferred else ()), used
    return (), used

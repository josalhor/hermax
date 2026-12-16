"""Shared, bounded intake for affine rows and exact guarded copies.

A copy (source, target, (guard, active)) represents
target = source when guard == active, otherwise target = 0.
Only complete complementary hard implications establish this relation.
The index is batch-local: it never publishes facts or allocates SAT variables.
"""

from .kernels import covers_bounds, intersect_bounds


class AffineBatch:
    def __init__(self, pending=None):
        self.pending = pending
        self.hard = []
        self.hard_set = set()
        self.ranges = {}
        self.copies = ()

    def add_hard(self, row):
        """Add a hard row or a proved consequence of the current batch."""
        if self.pending is not None:
            self.pending.add_hard(row)
        if row in self.hard_set:
            return
        self.hard.append(row)
        self.hard_set.add(row)
        self.ranges[row.a] = intersect_bounds(
            *self.ranges.get(row.a, (None, None)), row.lo, row.hi,
        )


def prepare_batch(entries, integers, booleans, work, *, pending=None):
    """Reuse an existing index or build one, returning (index, work spent).

    Exhaustion returns no index rather than a misleading partial recognition.
    Consumers must still charge their own search and arithmetic work.
    """
    if isinstance(entries, AffineBatch):
        return entries, 0
    batch = AffineBatch(pending)
    zeros = set()
    equalities = []
    used = 0
    for e in entries:
        charge = 1 + len(e.row.a)
        if used + charge > work:
            return None, used
        used += charge
        r = e.row
        if e.hard:
            batch.add_hard(r)
        elif e.guard is not None and pending is not None:
            pending.add_guarded(e.guard, r)
        if (not e.hard and e.guard is not None and e.guard[0] in booleans
              and e.guard[0] not in integers and r.eq and r.lo == 0):
            if len(r.a) == 1 and r.a[0][0] in integers:
                zeros.add((e.guard, r.a[0][0]))
            elif len(r.a) == 2:
                (i, a), (j, b) = r.a
                if i in integers and j in integers and a == -b and a:
                    equalities.append((e.guard, i, j))
    copies = {}
    for guard, i, j in equalities:
        if used + 2 > work:
            return None, used
        used += 2
        opposite = (guard[0], 1 - guard[1])
        for source, target in ((i, j), (j, i)):
            if (opposite, target) in zeros:
                copies[source, target, guard] = None
    batch.copies = tuple(copies)
    if pending is not None:
        pending.complete = True
    return batch, used


def derive_guarded_rows(entries, domains, integers, booleans, committed, *, work, pending=None):
    """Plan bounded guarded deductions, without model or encoder side effects.

    The batch contains only original rows and accepted unconditional
    consequences. Conditional bounds use a private overlay, never this index.
    Keep the existing inference order: conservation, capacity/cover projection,
    inverse products, then a single scoped query.
    """
    from collections import Counter
    from .conservation import gated_conservation
    from .demand_projection import project_demands
    from .gated_product import ProductIndex, inverse_product_bounds, conditional_product_bounds

    stats = dict(affine_batch_work=0, conservation_rows=0, conservation_work=0,
                 demand_projection_work=0, gated_product_work=0,
                 conditional_product_work=0)
    counts = Counter()
    batch, stats["affine_batch_work"] = prepare_batch(
        entries, integers, booleans, min(work // 8, 30000), pending=pending,
    )
    if batch is None:
        return (), (), stats, counts
    accepted = []

    def accept(row, kind):
        lo, hi = batch.ranges.get(row.a, (None, None))
        prior = committed.get(row.a)
        if prior is not None:
            lo, hi = intersect_bounds(lo, hi, prior.lo, prior.hi)
        if covers_bounds(lo, hi, row.lo, row.hi):
            return False
        accepted.append((row, kind))
        batch.add_hard(row)
        return True

    rows, stats["conservation_work"] = gated_conservation(
        batch, integers, booleans, work=min(work // 8, 30000),
    )
    for row in rows:
        if accept(row, "gated_conservation"):
            stats["conservation_rows"] += 1
    limit = min(work // 16, 30000)
    projected, stats["demand_projection_work"] = project_demands(
        batch, domains, integers, booleans, work=limit,
    )
    product_index = ProductIndex(batch, domains, integers, booleans)
    products, stats["gated_product_work"] = inverse_product_bounds(
        batch, domains, integers, booleans, work=limit, _index=product_index,
    )
    for row, kind in (*projected, *products):
        if accept(row, kind):
            counts[kind] += 1
    scopes, stats["conditional_product_work"] = conditional_product_bounds(
        batch, domains, integers, booleans, work=limit, _index=product_index,
    )
    direct = {r for r, _ in products}
    filtered = []
    for cutoff, cuts in scopes:
        cuts = tuple(r for r in cuts if r not in direct)
        if cuts:
            filtered.append((cutoff, cuts))
            counts["conditional_product_cuts"] += len(cuts)
    return tuple(accepted), tuple(filtered), stats, counts

"""Bounded projections of affine rows through exact guarded copies.

All rows use permanent hard premises. A scoped cutoff is only a private range
overlay. The common representation is sum(a*x) <= upper + sum(b*g), with
positive integer coefficients and signed Boolean coefficients. Consumers keep
their own cost and eligibility policy; none allocates SAT variables.
"""
from collections import ChainMap, Counter, defaultdict
from math import gcd

from .engine import Row, Exhausted
from .kernels import Budget, activity, ceildiv, covers_bounds, intersect_bounds


def gate_form(gates):
    """Expand sum(weight * [g == active]) into signed terms and offset."""
    return ([(g, a if active else -a) for g, active, a in gates],
            sum(a for _, active, a in gates if not active))


def gated_row(terms, gates, lo=None, hi=None):
    """Bound an expression minus a weighted sum of activation literals."""
    flags, offset = gate_form(gates)
    return Row.make([*terms, *((g, -a) for g, a in flags)],
                    None if lo is None else lo + offset,
                    None if hi is None else hi + offset)


def flag_signature(terms):
    return Row.make(terms).a, terms[0][1] > 0, gcd(*(a for _, a in terms))


def flag_upper(known, signature):
    form, positive, scale = signature
    lo, hi = known.get(form, (None, None))
    bound = hi if positive else None if lo is None else -lo
    return None if bound is None else scale * bound


def record_bound(known, row):
    lo, hi = known.get(row.a, (None, None))
    if covers_bounds(lo, hi, row.lo, row.hi):
        return False
    known[row.a] = intersect_bounds(lo, hi, row.lo, row.hi)
    return True


class AffineBatch:
    def __init__(self, pending=None):
        self.pending = pending
        self.hard = []
        self.hard_set = set()
        self.ranges = {}
        self.copies = ()
        self.targets = defaultdict(dict)

    def add_hard(self, row):
        """Add a hard row or a proved consequence of the current batch."""
        if self.pending is not None:
            self.pending.add_hard(row)
        if row in self.hard_set:
            return
        self.hard.append(row)
        self.hard_set.add(row)
        record_bound(self.ranges, row)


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
    budget = Budget(work)
    for e in entries:
        if not budget.charge(1 + len(e.row.a)):
            return None, budget.work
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
        if not budget.charge(2):
            return None, budget.work
        opposite = (guard[0], 1 - guard[1])
        for source, target in ((i, j), (j, i)):
            if (opposite, target) in zeros:
                copies[source, target, guard] = None
                batch.targets[source].setdefault(guard, target)
    batch.copies = tuple(copies)
    if pending is not None:
        pending.complete = True
    return batch, budget.work


def gated_conservation(entries, integer_ids, boolean_ids, *, work=30000, cap=64):
    """Infer sum(a_i * y_i) = k*g from sum(a_i*x_i) = k and
    g -> y_i=x_i, not g -> y_i=0 (also for complemented g).

    Every output is a consequence of the premises in both Boolean cases.
    Return only complete rows; a budget exit never produces a partial sum.
    """
    batch, used = prepare_batch(entries, integer_ids, boolean_ids, work)
    if batch is None:
        return (), used
    equalities, known = [], set()
    budget = Budget(work, used)

    for r in batch.hard:
        if not budget.charge(1 + len(r.a)):
            return (), budget.work
        if r.eq and 2 <= len(r.a) <= 32 and all(
            i in integer_ids and 0 < abs(a) <= 16 for i, a in r.a
        ) and abs(r.lo) <= 4096:
            equalities.append(r)
    if not budget.charge(len(batch.copies)):
        return (), budget.work
    mappings = batch.targets

    result = []
    for r in equalities:
        if len(result) >= cap:
            break
        # The smallest index is the cheapest candidate set to intersect.
        source = min((i for i, _ in r.a), key=lambda i: len(mappings.get(i, ())))
        for guard in sorted(mappings.get(source, ())):
            if not budget.charge(len(r.a) + 1):
                return tuple(result), budget.work
            if not all(guard in mappings.get(i, ()) for i, _ in r.a):
                continue
            targets = [(mappings[i][guard], a) for i, a in r.a]
            candidate = gated_row(targets, [(guard[0], guard[1], r.lo)], 0, 0)
            if candidate not in batch.hard_set and candidate not in known:
                known.add(candidate)
                result.append(candidate)
                if len(result) >= cap:
                    break
    return tuple(result), budget.work


def project_demands(entries, domains, integers, booleans, *, work=30000, cap=16, _index=None):
    """Return (row, kind) pairs and scan work for a permanent hard batch."""
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None:
        return (), used
    demands, capacities = [], set()
    known = ChainMap({}, batch.ranges)
    index = _index if _index is not None else ProjectionIndex(batch, domains, integers, booleans)
    budget = Budget(work, used)

    for r in batch.hard:
        if not budget.charge(8 * (1 + len(r.a))):
            return (), budget.work
        if r.lo is not None and r.lo > 0 and 2 <= len(r.a) <= 128 and all(
            a > 0 and index.nonnegative(i) for i, a in r.a
        ):
            demands.append(r)
        if not 2 <= len(r.a) <= 129:
            continue
        upper_side = index.upper(r)
        if upper_side is None:
            continue
        terms, flags, upper = upper_side
        if len(flags) != 1:
            continue
        g, a = flags[0]
        if (a > 0 and upper == 0) or (a < 0 and upper == -a):
            capacities.add((terms, g, a > 0, abs(a)))

    out = []

    def emit(row, kind, *, gate=None):
        if len(out) >= cap or not 1 <= len(row.a) <= 16:
            return
        if any(abs(a) > (256 if i == gate else 16) for i, a in row.a):
            return  # Do not add a new expensive weighted encoding.
        if not covers_bounds(*activity(row.a, domains), row.lo, row.hi) and record_bound(known, row):
            out.append((row, kind))

    # Project connected groups of demand rows onto their capacity flags.
    # Use a unique capacity owner for each demand variable. For each group,
    # ceil(max(demand coefficient / capacity coefficient)) is a valid scale.
    owners = {}
    groups = sorted(capacities)
    for k, (terms, _, _, _) in enumerate(groups):
        for i, a in terms:
            owners[i] = None if i in owners else (k, a)
    incident = defaultdict(list)
    eligible = []
    for r in demands:
        if all(owners.get(i) is not None for i, _ in r.a):
            keys = {owners[i][0] for i, _ in r.a}
            k = len(eligible)
            eligible.append((r, keys))
            for key in keys:
                incident[key].append(k)
    visited, seen_groups = set(), set()
    for start in range(len(eligible)):
        if start in visited or len(out) >= cap:
            continue
        stack = [start]
        visited.add(start)
        total, bound = defaultdict(int), 0
        while stack:
            r, keys = eligible[stack.pop()]
            bound += r.lo
            for i, a in r.a:
                total[i] += a
            for key in keys - seen_groups:
                seen_groups.add(key)
                for j in incident[key]:
                    if j not in visited:
                        visited.add(j)
                        stack.append(j)
        scales = defaultdict(int)
        for i, a in total.items():
            k, c = owners[i]
            scales[k] = max(scales[k], ceildiv(a, c))
        gates = [(groups[k][1], groups[k][2], scale * groups[k][3])
                 for k, scale in scales.items()]
        terms, constant = gate_form(gates)
        if len({g for g, _ in terms}) < len(total):
            emit(Row.make(terms, lo=bound-constant), "capacity_demand")

        # A hard cardinality cap also bounds the capacity of the OTHER
        # active groups. Condition on this group being active, then subtract
        # the largest k-1 remaining scaled capacities from total demand.
        # Distinct gates are required: counting groups is otherwise invalid.
        if not 2 <= len(scales) <= 16 or len(out) >= cap:
            continue
        flags = sorted((groups[k][1], 1 if groups[k][2] else -1)
                       for k in scales)
        if len({g for g, _ in flags}) != len(flags):
            continue
        cost = 4 * len(flags)**2 + sum(len(groups[k][0]) for k in scales)
        if not budget.charge(cost):
            continue
        upper = flag_upper(known, flag_signature(flags))
        if upper is None:
            continue
        count = upper + sum(a < 0 for _, a in flags)
        if not 1 <= count < len(flags):
            continue
        for k, scale in scales.items():
            terms_k, g, active, capacity = groups[k]
            if (len(terms_k) > 15 or any(a != 1 for _, a in terms_k)
                    or sum(domains[i].hi - domains[i].lo for i, _ in terms_k) > 512):
                continue
            other = sorted((s * groups[j][3] for j, s in scales.items() if j != k),
                           reverse=True)
            minimum = ceildiv(bound - sum(other[:count - 1]), scale)
            if not 0 < minimum <= min(capacity, 256):
                continue
            emit(gated_row(terms_k, [(g, active, minimum)], lo=0),
                 "capacity_minimum_load", gate=g)

    # For exact y = g*x, with x nonnegative, y <= x. Replace all gated
    # copies in a covering row by their sources, then coalesce coefficients.
    try:
        index.copies(budget)
    except Exhausted:
        return tuple(out), budget.work
    for r in demands:
        if len(out) >= cap:
            break
        groups = index.factor(r.a, complete=True)
        if groups is not None and 2*len(groups) <= len(r.a):
            emit(Row.make([(i, min(sum(weights.values()), r.lo))
                           for i, weights in groups.items()], lo=r.lo),
                 "gated_copy_demand")
    return tuple(out), budget.work


class ProjectionIndex:
    """Batch-local structural index; never stores scoped numerical bounds.

    The batch is append-only, with fixed domain and type inputs for this index.
    A completed prefix survives added rows and temporary range overlays.
    """
    def __init__(self, batch, domains, integers, booleans):
        self.batch = batch
        self.domains = domains
        self.integers = integers
        self.booleans = booleans
        self.mapping = None
        self._upper = {}
        self.layouts = []
        self.products = []
        self.relevant = defaultdict(int)
        self.cursor = 0

    def nonnegative(self, i):
        return i in self.integers and self.domains[i].lo >= 0

    def copies(self, budget):
        if self.mapping is None:
            budget.tick(len(self.batch.copies))
            mapping = {}
            for source, target, (g, active) in self.batch.copies:
                if self.nonnegative(source) and self.nonnegative(target):
                    mapping.setdefault(target, (source, g, active))
            self.mapping = mapping
        return self.mapping

    def factor(self, terms, *, complete=False):
        """Substitute exact copies, grouping by source and activation.

        With nonnegative terms, unmatched terms can be dropped for a lower
        bound. A complete substitution is required for an upper bound.
        """
        groups = defaultdict(Counter)
        for i, a in terms:
            if i in self.mapping:
                source, g, active = self.mapping[i]
                groups[source][g, active] += a
            elif complete:
                return None
        return groups

    def upper(self, row):
        """One normalized positive-integer upper side, or None.

        Structural cache is local to the immutable batch domain/type context;
        numerical flag bounds are intentionally not cached here.
        """
        if row not in self._upper:
            ints = [(i, a) for i, a in row.a if i in self.integers]
            result = None
            if ints and all(self.domains[i].lo >= 0 for i, _ in ints):
                sign = 1 if ints[0][1] > 0 else -1
                upper = row.hi if sign > 0 else None if row.lo is None else -row.lo
                flags = [(i, -sign*a) for i, a in row.a if i not in self.integers]
                if (upper is not None and all(sign*a > 0 for _, a in ints)
                        and all(i in self.booleans for i, _ in flags)):
                    result = (tuple((i, sign*a) for i, a in ints), flags, upper)
            self._upper[row] = result
        return self._upper[row]


    def refresh(self, work):
        budget = Budget(work)

        try:
            self.copies(budget)
            while self.cursor < len(self.batch.hard):
                r = self.batch.hard[self.cursor]
                budget.tick(3 * len(r.a) + 2)
                layout = (r.eq and r.lo > 0 and 2 <= len(r.a) <= 32
                          and all(a == 1 and self.nonnegative(i) for i, a in r.a))
                specs = []
                relevant = None
                side = self.upper(r)
                if side is not None:
                    ints, flags, upper = side
                    flag = None
                    if flags:
                        flag = flag_signature(flags)
                        if 2 <= len(flags) <= 64 and any(abs(a) > 1 for _, a in flag[0]):
                            relevant = flag[:2]
                    for source, weights in self.factor(ints).items():
                        budget.tick(len(weights) + 1)
                        n = len(weights)
                        if not 2 <= n <= 16 or len({g for g, _ in weights}) != n:
                            continue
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
            return False, budget.work
        return True, budget.work


def _inverse(index, *, work, cap, cutoff=None):
    """Evaluate the same structural product constraints under one range view."""
    known = ChainMap({}, index.batch.ranges)
    if cutoff is not None:
        record_bound(known, cutoff)
    domains = index.domains
    budget = Budget(work)
    out = []

    try:
        bounds = defaultdict(dict)
        for source, sig, upper, flag in index.products:
            budget.tick(1 + len(sig))
            if flag is not None:
                ceiling = flag_upper(known, flag)
                if ceiling is None:
                    continue
                upper += ceiling
            if upper < 0:
                continue
            old = bounds[source].get(sig)
            bounds[source][sig] = upper if old is None else min(old, upper)
        for layout in index.layouts:
            sources = [i for i, _ in layout.a]
            budget.tick(len(sources))
            if not all(i in bounds for i in sources):
                continue
            first = min(sources, key=lambda i: len(bounds[i]))
            for sig in sorted(bounds[first]):
                budget.tick(len(sources) + len(sig))
                if not all(sig in bounds[i] for i in sources):
                    continue
                terms, constant = gate_form(sig)
                # production=0 always survives this particular relaxation.
                lo, hi = 0, sum(a for _, _, a in sig)
                limits = [(domains[i].hi, bounds[i][sig]) for i in sources]
                while lo < hi:
                    budget.tick(len(limits))
                    p = (lo + hi + 1) // 2
                    if sum(min(ub, upper // p) for ub, upper in limits) >= layout.lo:
                        lo = p
                    else:
                        hi = p - 1
                if lo == sum(a for _, _, a in sig):
                    continue
                candidate = Row.make(terms, hi=lo - constant)
                if not record_bound(known, candidate):
                    continue
                out.append((candidate, "gated_product_upper"))
                if len(out) >= cap:
                    return tuple(out), budget.work
    except Exhausted:
        pass
    return tuple(out), budget.work


def product_bounds(entries, domains, integers, booleans, *, work=30000, cap=8, _index=None,
                   scoped=False, cutoff=None):
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None or not batch.copies:
        return (), used
    index = _index if _index is not None else ProjectionIndex(batch, domains, integers, booleans)
    complete, spent = index.refresh(work - used)
    used += spent
    if not complete or not index.layouts:
        return (), used
    if not scoped:
        inferred, spent = _inverse(index, work=work-used, cap=cap, cutoff=cutoff)
        return inferred, used + spent
    if not index.products:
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
        mn, mx = activity(form, domains)
        if positive and lo is not None and lo > mn:
            cutoff = Row(form, hi=lo)
        elif not positive and hi is not None and hi < mx:
            cutoff = Row(form, lo=hi)
        else:
            continue
        inferred, spent = _inverse(index, work=work-used, cap=cap, cutoff=cutoff)
        used += spent
        return (((cutoff, tuple(r for r, _ in inferred)),) if inferred else ()), used
    return (), used

def derive_guarded_rows(entries, domains, integers, booleans, committed, *, work, pending=None):
    """Plan bounded guarded deductions, without model or encoder side effects.

    Only accepted unconditional consequences enter the batch. Scoped bounds
    use private overlays. Preserve the existing inference and emission order.
    """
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
    index = ProjectionIndex(batch, domains, integers, booleans)
    projected, stats["demand_projection_work"] = project_demands(
        batch, domains, integers, booleans, work=limit, _index=index,
    )
    products, stats["gated_product_work"] = product_bounds(
        batch, domains, integers, booleans, work=limit, _index=index,
    )
    for row, kind in (*projected, *products):
        if accept(row, kind):
            counts[kind] += 1
    scopes, stats["conditional_product_work"] = product_bounds(
        batch, domains, integers, booleans, work=limit, _index=index, scoped=True,
    )
    direct = {r for r, _ in products}
    filtered = []
    for cutoff, cuts in scopes:
        cuts = tuple(r for r in cuts if r not in direct)
        if cuts:
            filtered.append((cutoff, cuts))
            counts["conditional_product_cuts"] += len(cuts)
    return tuple(accepted), tuple(filtered), stats, counts

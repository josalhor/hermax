"""Small demand projections through exact gates and capacity rows.

No search: a single incidence walk and nonnegative integer combinations.
Original constraints remain. Only compact, low-coefficient consequences are
returned; a repeated or ambiguous capacity owner is not used.
"""

from collections import ChainMap, defaultdict
from .engine import Row, ceildiv
from .affine_batch import prepare_batch
from .kernels import activity, covers_bounds, intersect_bounds


def project_demands(entries, domains, integers, booleans, *, work=30000, cap=16):
    """Return (row, kind) pairs and scan work for a permanent hard batch."""
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None:
        return (), used
    demands, capacities = [], set()
    known = ChainMap({}, batch.ranges)

    def nonnegative(i):
        return i in integers and domains[i].lo >= 0

    for r in batch.hard:
        cost = 8 * (1 + len(r.a))
        if used + cost > work:
            return (), used
        used += cost
        if r.lo is not None and r.lo > 0 and 2 <= len(r.a) <= 128 and all(
            a > 0 and nonnegative(i) for i, a in r.a
        ):
            demands.append(r)
        if not 2 <= len(r.a) <= 129:
            continue
        gates = [(i, a) for i, a in r.a if i in booleans and i not in integers]
        terms = [(i, a) for i, a in r.a if i in integers]
        if len(gates) != 1 or len(terms) + 1 != len(r.a):
            continue
        sign = 1 if terms[0][1] > 0 else -1
        if not all(sign*a > 0 and nonnegative(i) for i, a in terms):
            continue
        upper = r.hi if sign > 0 else None if r.lo is None else -r.lo
        g, a = gates[0]
        a *= sign
        # sum(c*x) <= M*g or M*(1-g).
        if (a < 0 and upper == 0) or (a > 0 and upper == a):
            capacities.add((tuple((i, sign*c) for i, c in terms), g, a < 0, abs(a)))

    out = []

    def emit(row, kind, *, gate=None):
        if len(out) >= cap or not 1 <= len(row.a) <= 16:
            return
        if any(abs(a) > (256 if i == gate else 16) for i, a in row.a):
            return  # Do not add a new expensive weighted encoding.
        lo, hi = known.get(row.a, (None, None))
        if covers_bounds(lo, hi, row.lo, row.hi):
            return
        mn, mx = activity(row.a, domains)
        if covers_bounds(mn, mx, row.lo, row.hi):
            return
        known[row.a] = intersect_bounds(lo, hi, row.lo, row.hi)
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
        terms = defaultdict(int)
        for k, scale in scales.items():
            _, g, active, capacity = groups[k]
            a = scale * capacity
            terms[g] += a if active else -a
            if not active:
                bound -= a
        if len(terms) < len(total):
            emit(Row.make(terms, lo=bound), "capacity_demand")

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
        if used + cost > work:
            continue
        used += cost
        negative = sum(a < 0 for _, a in flags)
        form = Row.make(flags).a
        lo, hi = known.get(form, (None, None))
        upper = hi if flags[0][1] > 0 else None if lo is None else -lo
        if upper is None:
            continue
        count = upper + negative
        if not 1 <= count < len(flags):
            continue
        # The earlier projection adjusted bound for complemented flags.
        # Restore the original demand lower bound before subtraction.
        demand = bound + sum(scale * groups[k][3] for k, scale in scales.items()
                             if not groups[k][2])
        for k, scale in scales.items():
            terms_k, g, active, capacity = groups[k]
            if (len(terms_k) > 15 or any(a != 1 for _, a in terms_k)
                    or sum(domains[i].hi - domains[i].lo for i, _ in terms_k) > 512):
                continue
            other = sorted((s * groups[j][3] for j, s in scales.items() if j != k),
                           reverse=True)
            minimum = ceildiv(demand - sum(other[:count - 1]), scale)
            if not 0 < minimum <= min(capacity, 256):
                continue
            emit(Row.make(
                list(terms_k) + [(g, -minimum if active else minimum)],
                lo=0 if active else minimum,
            ), "capacity_minimum_load", gate=g)

    # For exact y = g*x, with x nonnegative, y <= x. Replace all gated
    # copies in a covering row by their sources, then coalesce coefficients.
    sources = {}
    for source, target, guard in batch.copies:
        if used >= work:
            return tuple(out), used
        used += 1
        if nonnegative(source) and nonnegative(target):
            sources.setdefault(target, source)
    for r in demands:
        if len(out) >= cap:
            break
        if not all(i in sources for i, _ in r.a):
            continue
        terms = defaultdict(int)
        for i, a in r.a:
            terms[sources[i]] += a
        if 2*len(terms) <= len(r.a):
            # Nonnegative integral sources allow covering saturation.
            emit(Row.make([(i, min(a, r.lo)) for i, a in terms.items()], lo=r.lo),
                 "gated_copy_demand")
    return tuple(out), used

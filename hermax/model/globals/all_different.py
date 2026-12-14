from bisect import bisect_right
from collections import deque

from hermax.internal._clause_storage import ClauseStorage
from ..integer import binary as _binary_integer


def clause_costs(items):
    """Count pairwise clauses and bound bipartite clauses with fresh equality predicates."""
    events = {}

    def event(value, owners, interiors):
        previous = events.get(value, (0, 0))
        events[value] = previous[0] + owners, previous[1] + interiors

    for item in items:
        event(item.lb, 1, 0)
        event(item.ub + 1, -1, 0)
        if item.ub - item.lb > 1:
            event(item.lb + 1, 0, 1)
            event(item.ub, 0, -1)
    pairwise = bipartite = owners = interiors = 0
    previous = None
    for value, (owner_change, interior_change) in sorted(events.items()):
        if previous is not None:
            span = value - previous
            pairs = owners * (owners - 1) // 2
            pairwise += span * pairs
            # Interior equality predicates each need three defining clauses.
            amo = 3 * (owners - 1) - int(owners in (7, 8))
            column = pairs if owners <= 2 else min(pairs, amo) + 3 * interiors
            bipartite += span * column
        owners += owner_change
        interiors += interior_change
        previous = value
    return pairwise, bipartite


def prefer_bipartite(items):
    if len(items) < 2 or max(x.ub for x in items) - min(x.lb for x in items) + 1 < len(items):
        return False
    # Preserve the large-group route, which avoids quadratic variable-pair scans.
    if len(items) >= 32:
        return True
    pairwise, bipartite = clause_costs(items)
    return bipartite < pairwise


# Bound the total number of value-column entries, even if ladders already
# exist. Mixed domains retain the compact pairwise route for now.
_BINARY_COLUMN_BUDGET = 65_536


def binary_bipartite_costs(items):
    """Compare binary pairwise clauses with ladder completion + value AMOs.

    Identical domains make both estimates cheap, without enumerating values.
    Return None for groups outside the conservative materialization policy.
    """
    n = len(items)
    if n < 3 or not all(x._binary_primary for x in items):
        return None
    first = items[0]
    width = first.ub - first.lb
    values = width + 1
    if n * values > _BINARY_COLUMN_BUDGET or n > values:
        return None
    if any((x.lb, x.ub) != (first.lb, first.ub) for x in items):
        return None
    owners = [x._encoding_owner() for x in items]
    if len({id(x) for x in owners}) != n:
        return None
    pairs = n * (n - 1) // 2
    pairwise = pairs * (4 * width.bit_length() + 1)
    # Reuse the order encoder's column estimate. Binary equality predicates
    # also need positive two-clause aliases at the two domain endpoints.
    _, columns = clause_costs(items)
    columns += 4 * n
    for owner in owners:
        columns += _binary_integer.ladder_cost(owner)
        # Existing exact-value predicates need no new defining clauses.
        columns -= 3 * len(owner._eq_lits)
        columns += int(owner.lb in owner._eq_lits) + int(owner.ub in owner._eq_lits)
    return pairwise, columns


def prefer_binary_bipartite(items):
    costs = binary_bipartite_costs(items)
    return costs is not None and costs[1] < costs[0]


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
        analysis = _matching_filter(domains)
        return None if analysis is None else analysis[0]
    # Wide domains can accommodate any matching of the narrow domains.
    analysis = _matching_filter([domains[i] for i in small])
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


def integer_pairwise_rows(model, items):
    rows = ClauseStorage()
    supported = _supported_intervals(items)
    if supported is None:
        rows.append(())
        return rows

    # Pruning belongs to the guarded positive relation, never to the variables.
    for item, runs in zip(items, supported):
        if runs != [(item.lb, item.ub)]:
            rows.extend(item._allowed_runs(runs)._enforcement_rows())

    for i, left in enumerate(items):
        for j in range(i + 1, len(items)):
            right = items[j]
            if left.ub < right.lb or right.ub < left.lb:
                continue
            common = _intersections(supported[i], supported[j])
            if (
                left._binary_primary
                or right._binary_primary
                or left._threshold_lits is right._threshold_lits
            ):
                if next(common, None) is not None:
                    rows.extend((left != right)._enforcement_rows())
                continue
            # Keep the original ladder boundaries even at a pruned endpoint.
            for lo, hi in common:
                for value in range(lo, hi + 1):
                    rows.append(
                        tuple(
                            -model._lit_to_dimacs(atom)
                            for x in (left, right)
                            for atom in x._exact_value_atoms(value)
                        )
                    )
    return rows


def _supported_intervals(items, excluded=()):
    """Match blocks of interchangeable values without expanding integer domains."""
    bounds = [(x.lb, x.ub) for x in items]
    if all(hi - lo + 1 >= len(items) or any(lo <= v <= hi for v in excluded) for lo, hi in bounds):
        return [[pair] for pair in bounds]
    if all(pair == bounds[0] for pair in bounds):
        return None
    edges = sorted({v for lo, hi in bounds for v in (lo, hi + 1)})
    index = {v: i for i, v in enumerate(edges)}
    domains = [range(index[lo], index[hi + 1]) for lo, hi in bounds]
    capacities = [b - a for a, b in zip(edges, edges[1:])]
    # All values in a block have identical owners. An exception in
    # that block gives it unlimited capacity for this matching.
    if excluded:
        for v in excluded:
            if edges[0] <= v < edges[-1]:
                capacities[bisect_right(edges, v) - 1] = len(items)
    analysis = _matching_filter(domains, capacities)
    if analysis is None:
        return None
    supported = []
    for blocks in analysis[0]:
        runs = []
        for block in blocks:
            lo, hi = edges[block], edges[block + 1] - 1
            if runs and runs[-1][1] + 1 == lo:
                lo = runs.pop()[0]
            runs.append((lo, hi))
        supported.append(runs)
    return supported


def _intersections(left, right):
    """Yield intersections of sorted, disjoint runs."""
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i]
        c, d = right[j]
        if a <= d and c <= b:
            yield max(a, c), min(b, d)
        if b <= d:
            i += 1
        if d <= b:
            j += 1


def _matching_filter(domains, capacities=None, minimum=None):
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

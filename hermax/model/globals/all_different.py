from collections import deque

from .. import _binary_integer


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
            column = pairs if owners <= 2 else min(pairs, 3 * (owners - 1)) + 3 * interiors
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


def _matching_filter(domains):
    n = len(domains)
    values = tuple(dict.fromkeys(value for domain in domains for value in domain))
    indices = {value: i for i, value in enumerate(values)}
    rows = [[indices[value] for value in domain] for domain in domains]
    owner = [-1] * len(values)
    match = [-1] * n
    for start in range(n):
        queue = deque([start])
        via = {}
        end = -1
        while queue and end < 0:
            x = queue.popleft()
            for value in rows[x]:
                if value in via:
                    continue
                via[value] = x
                if owner[value] < 0:
                    end = value
                    break
                queue.append(owner[value])
        if end < 0:
            return None
        while end >= 0:
            x = via[end]
            previous = match[x]
            match[x] = end
            owner[end] = x
            end = previous

    graph = [[] for _ in range(n + len(values))]
    reverse = [[] for _ in graph]
    for x, row in enumerate(rows):
        for value in row:
            a, b = (n + value, x) if match[x] == value else (x, n + value)
            graph[a].append(b)
            reverse[b].append(a)

    # Alternating paths to spare values and alternating cycles preserve support.
    reachable = {n + value for value, x in enumerate(owner) if x < 0}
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
        kept = [values[v] for v in row if match[x] == v or n + v in reachable
                or component[x] == component[n + v]]
        supported.append(domains[x] if len(kept) == len(row) else kept)
    required = {value for i, value in enumerate(values) if n + i not in reachable}
    return supported, required

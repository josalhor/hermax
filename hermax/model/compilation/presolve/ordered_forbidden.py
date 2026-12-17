"""Factor complete ordered ternary exclusion families through value occupancy.

If x[0] < ... < x[n-1] and every ordered triple obeys the same affine
disequality, the constraint is exactly a set of forbidden occupied triples.
No symmetry breaking, and no loss of individual variable assignments.
"""

from collections import defaultdict
from dataclasses import dataclass
from math import comb, gcd
from ...expressions import ClauseGroup


@dataclass(frozen=True, slots=True)
class OrderedFamily:
    owners: tuple
    positions: tuple
    forbidden: tuple


def recognize(
    strict_orders, disequalities, domains, *, max_span=128, max_clauses=4096, max_groups=4
):
    """Recognize only complete families on a proven strict total order.

    strict_orders: pairs (lower semantic ID, higher semantic ID).
    disequalities: (payload index, [(atom, coefficient)], right-hand side).
    domains: declared hulls, indexed by semantic ID.
    """
    if len(disequalities) < 20:
        return ()
    vertices = {i for _, terms, _ in disequalities for i, _ in terms}
    successors = defaultdict(set)
    predecessors = defaultdict(set)
    for lower, higher in strict_orders:
        if lower in vertices and higher in vertices and lower != higher:
            successors[lower].add(higher)
            predecessors[higher].add(lower)
    remaining = set(vertices)
    components = []
    while remaining:
        root = remaining.pop()
        stack, component = [root], {root}
        while stack:
            v = stack.pop()
            for u in successors[v] | predecessors[v]:
                if u in remaining:
                    remaining.remove(u)
                    component.add(u)
                    stack.append(u)
        if 6 <= len(component) <= 32:
            components.append(component)

    # Assign rows to components once; avoid scanning all disequalities for
    # every disconnected chain in a large model.
    components.sort(key=min)
    component_of = {i: k for k, comp in enumerate(components) for i in comp}
    component_rows = defaultdict(list)
    for item in disequalities:
        _, terms, _ = item
        if len(terms) != 3:
            continue
        k = component_of.get(terms[0][0])
        if k is not None and all(component_of.get(i) == k for i, _ in terms):
            component_rows[k].append(item)
    result = []
    for component_index, component in enumerate(components):
        indegree = {v: len(predecessors[v]) for v in component}
        ready = [v for v in component if not indegree[v]]
        order = []
        # A unique topological ordering of a DAG entails every consecutive
        # strict comparison. Ambiguous or cyclic components are rejected.
        while len(ready) == 1:
            v = ready.pop()
            order.append(v)
            for u in sorted(successors[v]):
                indegree[u] -= 1
                if indegree[u] == 0:
                    ready.append(u)
        if len(order) != len(component):
            continue
        lo = min(domains[i].lo for i in order)
        hi = max(domains[i].hi for i in order)
        if hi - lo + 1 > max_span:
            continue
        rank = {i: k for k, i in enumerate(order)}
        groups = defaultdict(lambda: defaultdict(list))
        for index, terms, rhs in component_rows[component_index]:
            if len(terms) != 3 or any(i not in rank or not a for i, a in terms):
                continue
            terms = sorted(terms, key=lambda t: rank[t[0]])
            ids = tuple(i for i, _ in terms)
            if len(set(ids)) != 3:
                continue
            a = tuple(c for _, c in terms)
            divisor = gcd(*a)
            if rhs % divisor:
                continue  # tautological disequality, not a family member
            divisor = divisor if a[0] > 0 else -divisor
            pattern = tuple(c // divisor for c in a), rhs // divisor
            groups[pattern][ids].append(index)

        required = comb(len(order), 3)
        values = tuple(
            v for v in range(lo, hi + 1) if any(domains[i].lo <= v <= domains[i].hi for i in order)
        )
        value_set = set(values)
        for ((a, b, c), rhs), triples in sorted(groups.items()):
            # Since each key is a distinct ordered triple of the same owners,
            # this count certifies the entire family without enumerating it.
            if len(triples) != required:
                continue
            forbidden = []
            limit = min(max_clauses, 8 * required)
            for j, y in enumerate(values):
                for x in values[:j]:
                    z, rem = divmod(rhs - a * x - b * y, c)
                    if rem == 0 and z > y and z in value_set:
                        forbidden.append((x, y, z))
                        if len(forbidden) > limit:
                            break
                if len(forbidden) > limit:
                    break
            if len(forbidden) > limit:
                continue
            positions = tuple(sorted(i for indices in triples.values() for i in indices))
            result.append(OrderedFamily(tuple(order), positions, tuple(forbidden)))
            if len(result) >= max_groups:
                return tuple(result)
    return tuple(result)


def encode(model, owners, forbidden):
    """Exact OR of existing integer-value predicates, then sparse nogoods."""

    physical = [x._physical_integer() for x in owners]
    rows = []
    occupied = {}
    for value in sorted({v for triple in forbidden for v in triple}):
        dims = tuple(
            dict.fromkeys(
                model._lit_to_dimacs(x == value) for x in physical if x.lb <= value <= x.ub
            )
        )
        if not dims:
            continue
        if len(dims) == 1:
            occupied[value] = dims[0]
            continue
        out = model.fresh_internal_bool().id
        occupied[value] = out
        rows.extend((-d, out) for d in dims)
        rows.append((-out, *dims))
    rows.extend(
        tuple(-occupied[v] for v in triple)
        for triple in forbidden
        if all(v in occupied for v in triple)
    )
    return ClauseGroup._from_dimacs_trusted(model, rows)

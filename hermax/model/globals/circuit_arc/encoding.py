"""Sparse positive encoding of a directed Hamiltonian circuit."""

from collections import deque
from numbers import Integral

from hermax.internal._clause_storage import ClauseStorage

from ..all_different import filter_domains
from ...expressions import ClauseGroup, Literal, _BooleanComposition, _ensure_model, sum_expr
from .preprocess import prepare_circuit
from .root import choose_root as _choose_root, components_without_root, rank_budget
from .subtours import append_component_rows
from ..common import (
    _defer_global,
    _physical_value,
    _permutation_facts,
    _flatten,
    _defined,
    _or_indicator,
)


def _reverse_graph(outgoing):
    incoming = [[] for _ in outgoing]
    for tail, heads in enumerate(outgoing):
        for head in heads:
            incoming[head].append(tail)
    return incoming


def _component_distances(graph, boundary, component_of, component):
    """Find shortest distances from the entry or exit vertices of one component."""
    distances = dict.fromkeys(boundary, 0)
    queue = deque(boundary)
    while queue:
        node = queue.popleft()
        for neighbor in graph[node]:
            if component_of[neighbor] == component and neighbor not in distances:
                distances[neighbor] = distances[node] + 1
                queue.append(neighbor)
    return distances


_PREPROCESS = "degree_contract"
_MAX_ROUNDS = 4
_SUBTOURS = "auto"


def circuit_arcs(
    model,
    arcs,
    *,
    preprocess_strategy=_PREPROCESS,
    preprocess_max_rounds=_MAX_ROUNDS,
    subtour_strategy=_SUBTOURS,
    stats=None,
):
    """Build a circuit constraint with private controls for encoding experiments."""
    if subtour_strategy not in (
        "unary",
        "binary",
        "binary_order",
        "vee",
        "hybrid",
        "cycles",
        "auto",
    ):
        raise ValueError(f"Unknown subtour strategy: {subtour_strategy}")
    nodes = {}
    edges = {}
    node_type = None
    for tail, head, active in arcs:
        for node in (tail, head):
            if isinstance(node, str):
                kind = str
            elif isinstance(node, Integral) and not isinstance(node, bool):
                kind = int
            else:
                raise TypeError("CircuitArcs node ids must be integers or strings.")
            if node_type is not None and kind is not node_type:
                raise TypeError("CircuitArcs node ids must all be integers or all be strings.")
            node_type = kind
            nodes.setdefault(node, len(nodes))
        if not isinstance(active, (Literal, bool)):
            raise TypeError("CircuitArcs selectors must be Hermax literals or bools.")
        _ensure_model(model, active)
        edge = nodes[tail], nodes[head]
        if edge in edges:
            raise ValueError(f"CircuitArcs does not support parallel edges: {(tail, head)!r}.")
        # Preserve the endpoints even when the selector is permanently false.
        if active is model._const_lits.get(True):
            active = True
        elif active is model._const_lits.get(False):
            active = False
        edges[edge] = active

    if len(nodes) < 2:
        raise ValueError("CircuitArcs requires at least two nodes.")

    result = _BooleanComposition(
        model,
        lambda: _encode(
            model,
            len(nodes),
            edges,
            preprocess_strategy=preprocess_strategy,
            preprocess_max_rounds=preprocess_max_rounds,
            subtour_strategy=subtour_strategy,
            stats=stats,
        ),
        lambda: _invalid_circuit(model, len(nodes), edges),
    )

    result._semantic_deferred = model._definitions.requires_compilation(
        active.id for active in edges.values() if isinstance(active, Literal)
    )
    return result


def circuit_successors(model, successors):
    size = len(successors)
    if size < 2:
        raise ValueError("Circuit requires at least two successors.")

    return _defer_global(
        model,
        lambda: _lower_successors(model, tuple(map(_physical_value, successors))),
        facts=_permutation_facts(successors, exclude_diagonal=True),
    )


def _lower_successors(model, successors):
    size = len(successors)
    edges = {
        (i, j): True if x.lb == x.ub else x == j
        for i, x in enumerate(successors)
        for j in range(max(0, x.lb), min(size - 1, x.ub) + 1)
        if i != j
    }

    def positive():
        tour = _encode(model, size, edges)
        # The projection omits loops. Exclude them directly on order bits
        # so propagation need not reconstruct the outgoing disjunction.
        exclusions = [
            x.forbid_interval(i, i)
            for i, x in enumerate(successors)
            if not x._binary_primary and x.lb <= i <= x.ub
        ]
        return _flatten(model, [tour, *exclusions]) if exclusions else tour

    return _BooleanComposition(
        model, positive, lambda: _invalid_circuit(model, size, edges, functional=True)
    )


def _invalid_circuit(model, size, edges, *, functional=False):
    """Witness an invalid degree or a nonempty outgoing-closed set avoiding node 0."""

    incoming = [[] for _ in range(size)]
    outgoing = [[] for _ in range(size)]
    bad = []
    for (u, v), active in edges.items():
        if active is False:
            continue
        if u == v:
            if active is True:
                return ClauseGroup._from_dimacs_trusted(model, ())
            bad.append(active)
        else:
            outgoing[u].append(active)
            incoming[v].append(active)
    # Successors select at most n non-loop arcs in range. Covering all n
    # targets therefore proves both degree conditions and valid domains.
    groups = incoming if functional else outgoing + incoming
    for group in groups:
        fixed = sum(active is True for active in group)
        if fixed > 1 or not group:
            return ClauseGroup._from_dimacs_trusted(model, ())
        if functional:
            if not fixed:
                bad.append(~_or_indicator(model, group))
        elif fixed == 1:
            bad.extend(active for active in group if active is not True)
        elif len(group) == 1:
            bad.append(~group[0])
        else:
            bad.append(~_defined(model, sum_expr(group) == 1))

    # The empty set disables the witness when a degree already fails.
    # With valid degrees a proper closed set exists exactly for a subtour.
    subset = [None] + [model.fresh_internal_bool() for _ in range(size - 1)]
    dim = model._lit_to_dimacs
    rows = [tuple(dim(literal) for literal in (*bad, *subset[1:]))]
    for (u, v), active in edges.items():
        if u == 0 or u == v or active is False:
            continue
        row = [-dim(subset[u])]
        if active is not True:
            row.append(-dim(active))
        if v != 0:
            row.append(dim(subset[v]))
        rows.append(tuple(row))
    return ClauseGroup._from_dimacs_trusted(model, rows)


def _original_degree_facts(model, size, edges):
    """Keep useful facts about the selectors of arcs eliminated by presolve."""
    incoming = [[] for _ in range(size)]
    outgoing = [[] for _ in range(size)]
    for (tail, head), active in edges.items():
        if tail != head and active is not False:
            outgoing[tail].append(active)
            incoming[head].append(active)
    for bucket in outgoing + incoming:
        if len(bucket) > 1 and not any(lit is True for lit in bucket):
            dims = [model._lit_to_dimacs(lit) for lit in bucket]
            if len({abs(dim) for dim in dims}) == len(dims):
                yield dims


def _encode(
    model,
    size,
    edges,
    *,
    preprocess_strategy=_PREPROCESS,
    preprocess_max_rounds=_MAX_ROUNDS,
    subtour_strategy=_SUBTOURS,
    stats=None,
):
    original_size, original_edges = size, edges
    result = prepare_circuit(
        model,
        size,
        edges,
        filter_domains=filter_domains,
        strategy=preprocess_strategy,
        max_rounds=preprocess_max_rounds,
    )
    if result is None:
        if stats is not None:
            stats.append(dict(stage="preprocessing", infeasible=True))
        return ClauseGroup._from_dimacs_trusted(model, [()])
    size, edges, preprocessing_rows, preprocessing_stats = result
    if stats is not None:
        stats.append(dict(stage="preprocessing", **preprocessing_stats))
    exactly_one = []
    if preprocessing_rows or size != original_size:
        exactly_one.extend(_original_degree_facts(model, original_size, original_edges))
    if size == 0:
        return ClauseGroup._from_dimacs_trusted(model, preprocessing_rows, eo_groups=exactly_one)

    successors = [[] for _ in range(size)]
    fixed_successor = {}
    for (tail, head), active in edges.items():
        if active is True:
            if tail == head or tail in fixed_successor:
                return ClauseGroup._from_dimacs_trusted(model, [()])
            fixed_successor[tail] = head
        if active is not False and tail != head:
            successors[tail].append(head)

    predecessors = _reverse_graph(successors)
    components = components_without_root(successors, predecessors)
    discarded = set()
    # Acyclic graphs without the root are handled entirely by the component
    # order below. In other graphs every tour still needs a perfect matching.
    if len(components) < size - 1:
        domains = successors
        if fixed_successor:
            domains = successors.copy()
            for node, head in fixed_successor.items():
                domains[node] = [head]
        supported = filter_domains(domains)
        if supported is None:
            return ClauseGroup._from_dimacs_trusted(model, [()])
        discarded = {
            (tail, head)
            for tail, (heads, remaining) in enumerate(zip(successors, supported))
            if heads is not remaining
            for head in set(heads).difference(remaining)
        }
        if discarded:
            successors = supported
            predecessors = _reverse_graph(successors)
            components = components_without_root(successors, predecessors)

    root, components = _choose_root(successors, predecessors, components)
    if stats is not None:
        stats.append(
            dict(
                stage="root",
                root=root,
                rank_budget=rank_budget(components),
                vertices=size,
                arcs=sum(map(len, successors)),
            )
        )
    component_of = [-1] * size
    for index, component in enumerate(components):
        for node in component:
            component_of[node] = index

    outgoing = [[] for _ in range(size)]
    incoming = [[] for _ in range(size)]
    entries = [set() for _ in components]
    exits = [set() for _ in components]
    boundaries = [False] * (len(components) + 1)
    available = {}
    rows = ClauseStorage(preprocessing_rows)
    units = {}

    def forbid_together(selectors):
        clause = tuple(
            dict.fromkeys(-model._lit_to_dimacs(lit) for lit in selectors if lit is not True)
        )
        if len(clause) == 1:
            units[clause[0]] = None
        elif not any(-dim in clause for dim in clause):
            rows.append(clause)

    for (tail, head), active in edges.items():
        if active is False:
            continue
        tail_component = component_of[tail]
        head_component = len(components) if head == root else component_of[head]
        # A tour without the root is a path through every component in
        # topological order. Its arcs can only cross to the next component.
        if (
            tail == head
            or (tail, head) in discarded
            or head_component - tail_component not in (0, 1)
        ):
            forbid_together((active,))
            continue
        available[tail, head] = active
        outgoing[tail].append(active)
        incoming[head].append(active)
        if tail_component != head_component:
            boundaries[head_component] = True
            if tail != root:
                exits[tail_component].add(tail)
            if head != root:
                entries[head_component].add(head)

    if not all(boundaries) or () in rows:
        return ClauseGroup._from_dimacs_trusted(model, [()])

    if size > 2:
        for (tail, head), active in available.items():
            if tail < head and (head, tail) in available:
                forbid_together((active, available[head, tail]))

    for selectors in outgoing + incoming:
        fixed = sum(lit is True for lit in selectors)
        if not selectors or fixed > 1:
            return ClauseGroup._from_dimacs_trusted(model, [()])
        literals = [lit for lit in selectors if lit is not True]
        dims = [model._lit_to_dimacs(lit) for lit in literals]
        if fixed:
            units.update(dict.fromkeys(-dim for dim in dims))
        elif len(literals) == 1:
            units[dims[0]] = None
        else:
            rows.extend((sum_expr(literals) == 1)._compile_clauses()._enforcement_rows())
            if len({abs(dim) for dim in dims}) == len(dims):
                exactly_one.append(dims)

    # Degree constraints give a cycle cover. Every subtour avoids the root
    # and is entirely inside a component of the graph without that root.
    incident = [{} for _ in components]
    for (tail, head), active in available.items():
        a, b = component_of[tail], component_of[head]
        if a >= 0 and len(components[a]) >= 3:
            incident[a][tail, head] = active
        if b >= 0 and b != a and len(components[b]) >= 3:
            incident[b][tail, head] = active

    for index, component in enumerate(components):
        if len(component) < 3:  # Two-node cycles already have a direct clause.
            continue

        # A valid tour visits each component in one contiguous segment.
        # At a vertex, the distances bound the steps before and after it.
        lower = _component_distances(successors, entries[index], component_of, index)
        remaining = _component_distances(predecessors, exits[index], component_of, index)
        last = len(component) - 1
        if any(lower[node] + remaining[node] > last for node in component):
            return ClauseGroup._from_dimacs_trusted(model, [()])
        append_component_rows(
            model,
            rows,
            component,
            incident[index],
            component_of,
            index,
            lower,
            remaining,
            strategy=subtour_strategy,
            stats=stats,
        )

    rows.extend((dim,) for dim in units)
    return ClauseGroup._from_dimacs_trusted(model, rows, eo_groups=exactly_one)

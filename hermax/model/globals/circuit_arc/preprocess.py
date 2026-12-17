"""Optional CircuitArcs preprocessing during lowering. All implied units stay local.

Input selectors are signed DIMACS integers or Python bools. Output contains
simplified selectors and the implied original-literal units. None = impossible.
No solver calls. 'degree' is linear (amortized union-find for forced paths);
'bridges' adds one forward/reverse dominator pass, then propagates again.
"""

from collections import defaultdict, deque

from .root import _dfs, _tree, choose_root, components_without_root
from .root import dominators as _dominators


def strong_bridges(out, inc, *, dominators=_dominators):
    """Return strong bridges of a strongly connected simple digraph.

    Return None if not strongly connected. A flow-graph bridge is the sole
    edge entering a nonroot dominator subtree. Such an edge necessarily
    enters the subtree root itself. Strong bridges are the union of the
    flow-graph bridges in the graph and its reversal.
    """
    n = len(out)
    if n < 2:
        return set()
    result = set()
    for graph, reverse, flipped in ((out, inc, False), (inc, out, True)):
        parent, order, _ = _dfs(graph)
        if len(order) != n:
            return None
        d = dominators(reverse, parent, order)
        _, _, pos, size = _tree(d)
        for v in range(1, n):
            entering = [u for u in reverse[v] if not pos[v] <= pos[u] < pos[v] + size[v]]
            if len(entering) == 1:
                u = entering[0]
                result.add((v, u) if flipped else (u, v))
    return result


def preprocess(n, edges, *, strategy="degree", forbidden=()):
    """Return (simplified_edges, unit_literals, stats), or None if UNSAT.

    Strategies: degree = degree + alias + forced-path propagation; bridges
    = degree plus one strong-bridge pass. Original selectors are never lost:
    emitted units bind them whenever the circuit constraint is enabled.
    """
    if strategy not in {"degree", "bridges"}:
        raise ValueError(f"Unknown preprocessing strategy: {strategy}")
    keys = list(edges)
    selectors = list(edges.values())
    index = {e: i for i, e in enumerate(keys)}
    outgoing = [set() for _ in range(n)]
    incoming = [set() for _ in range(n)]
    occurrences = defaultdict(list)
    state = [-1] * len(keys)
    chosen_out = [-1] * n
    chosen_in = [-1] * n
    assignments = {}
    queue = deque()
    parent = list(range(n))
    size = [1] * n
    start = list(range(n))
    end = list(range(n))
    bridge_count = 0

    def find(v):
        while parent[v] != v:
            parent[v] = parent[parent[v]]
            v = parent[v]
        return v

    for i, ((u, v), x) in enumerate(zip(keys, selectors)):
        outgoing[u].add(i)
        incoming[v].add(i)
        if isinstance(x, bool):
            queue.append((i, x))
        else:
            occurrences[abs(x)].append(i)
        if u == v:
            queue.append((i, False))

    def check_degree(group):
        if not group:
            return False
        if len(group) == 1:
            queue.append((next(iter(group)), True))
        return True

    def apply(i, value):
        if state[i] != -1:
            return state[i] == value
        state[i] = int(value)
        u, v = keys[i]
        if not value:
            outgoing[u].remove(i)
            incoming[v].remove(i)
            return check_degree(outgoing[u]) and check_degree(incoming[v])
        if chosen_out[u] != -1 or chosen_in[v] != -1:
            return False
        chosen_out[u] = chosen_in[v] = i
        for j in outgoing[u]:
            if j != i:
                queue.append((j, False))
        for j in incoming[v]:
            if j != i:
                queue.append((j, False))
        a, b = find(u), find(v)
        if a == b:
            return size[a] == n
        # Distinct forced paths join end-to-start. The next closing edge
        # would make a forbidden subtour unless this path spans all nodes.
        first, last = start[a], end[b]
        if size[a] < size[b]:
            a, b = b, a
        parent[b] = a
        size[a] += size[b]
        start[a], end[a] = first, last
        if size[a] < n:
            j = index.get((last, first))
            if j is not None:
                queue.append((j, False))
        return True

    def drain():
        while queue:
            i, value = queue.popleft()
            x = selectors[i]
            if isinstance(x, bool):
                if x != value or not apply(i, value):
                    return False
            else:
                var = abs(x)
                truth = value == (x > 0)
                if var in assignments:
                    if assignments[var] != truth:
                        return False
                    continue
                assignments[var] = truth
                for j in occurrences[var]:
                    if not apply(j, truth == (selectors[j] > 0)):
                        return False
        return True

    for edge in forbidden:
        queue.append((index[edge], False))

    for group in outgoing + incoming:
        if not check_degree(group):
            return None
    if not drain():
        return None
    if strategy == "bridges":
        out = [[keys[i][1] for i in g] for g in outgoing]
        inc = [[keys[i][0] for i in g] for g in incoming]
        bridges = strong_bridges(out, inc)
        if bridges is None:
            return None
        bridge_count = len(bridges)
        for e in sorted(bridges):
            queue.append((index[e], True))
        if not drain():
            return None
    # Without assignments, the only fixed states came from input constants.
    simplified = edges
    if assignments:
        simplified = {e: x if s == -1 else bool(s) for e, x, s in zip(keys, selectors, state)}
    units = tuple(var if val else -var for var, val in assignments.items())
    return (
        simplified,
        units,
        dict(
            forced_literals=len(units),
            fixed_true=state.count(1),
            fixed_false=state.count(0),
            strong_bridges=bridge_count,
        ),
    )


def preprocess_model(model, n, edges, *, strategy):
    dims = {e: x if isinstance(x, bool) else model._lit_to_dimacs(x) for e, x in edges.items()}
    result = preprocess(n, dims, strategy=strategy)
    if result is None:
        return None
    reduced, units, stats = result
    if reduced is dims:
        return edges, [], stats
    return (
        {e: x if isinstance(x, bool) else edges[e] for e, x in reduced.items()},
        [(x,) for x in units],
        stats,
    )


def contract_forced_paths(n, edges, *, origins=None):
    """Contract maximal fixed-True paths after preprocess (O(n+m)).

    Return (vertex_count, contracted_edges, stats). A zero vertex count
    denotes an already fixed Hamiltonian cycle, not an empty input graph.
    Input MUST be degree-propagated, with premature cycles rejected, and
    every original fixed-literal assignment must be enforced separately.
    Works with either DIMACS selectors or actual model Literal objects;
    unknown selectors are transferred unchanged, never reified or merged.
    """
    fixed = []
    available = len(edges)
    for edge, x in edges.items():
        if x is True:
            fixed.append(edge)
        elif x is False:
            available -= 1
    forced = len(fixed)

    def stats(new_n, new_m, solved=False):
        return dict(
            original_vertices=n,
            contracted_vertices=new_n,
            vertices_removed=n - new_n,
            original_available_arcs=available,
            contracted_arcs=new_m,
            contracted_forced_arcs=forced,
            fully_forced=solved,
        )

    if not forced:
        if available == len(edges):
            return n, edges, stats(n, available)
        # Propagation may have removed edges without fixing any paths.
        reduced = {edge: x for edge, x in edges.items() if x is not False}
        if origins is not None:
            for edge in edges.keys() - reduced.keys():
                del origins[edge]
        return n, reduced, stats(n, available)

    succ = [-1] * n
    pred = [-1] * n
    for u, v in fixed:
        if succ[u] != -1 or pred[v] != -1 or u == v:
            raise ValueError("Contraction requires consistent forced degrees")
        succ[u], pred[v] = v, u

    component = [-1] * n
    paths = []
    for first in range(n):
        if pred[first] != -1:
            continue
        last = first
        k = len(paths)
        component[last] = k
        while succ[last] != -1:
            last = succ[last]
            if component[last] != -1:
                raise ValueError("Forced paths overlap")
            component[last] = k
        paths.append((first, last))

    if not paths:
        # Degree propagation should have rejected all proper forced cycles.
        # Check explicitly so misuse cannot silently accept several cycles.
        if forced != n:
            raise ValueError("Incomplete forced cycle")
        u = succ[0]
        count = 1
        while u != 0 and count < n:
            u = succ[u]
            count += 1
        if u != 0 or count != n or any(x is not True and x is not False for x in edges.values()):
            raise ValueError("Contraction requires a fully propagated Hamiltonian cycle")
        if origins is not None:
            origins.clear()
        return 0, {}, stats(0, 0, True)
    if -1 in component or len(paths) < 2:
        raise ValueError(
            "Contraction requires propagation of closing arcs and rejection of proper cycles"
        )

    reduced = {}
    new_origins = {} if origins is not None else None
    for (u, v), x in edges.items():
        if x is True or x is False:
            continue
        a, b = component[u], component[v]
        # All other arcs are false by degree/path propagation. There is
        # exactly one possible original endpoint pair for any superedge.
        if a == b or u != paths[a][1] or v != paths[b][0]:
            raise ValueError("Unpropagated residual arc in forced-path contraction")
        if (a, b) in reduced:
            raise ValueError("Parallel contracted arcs are unexpected")
        reduced[a, b] = x
        if origins is not None:
            new_origins[a, b] = origins[u, v]
    if origins is not None:
        origins.clear()
        origins.update(new_origins)
    return len(paths), reduced, stats(len(paths), len(reduced))


def _graph(n, edges):
    out, inc = [[] for _ in range(n)], [[] for _ in range(n)]
    for (u, v), x in edges.items():
        if x is not False:
            out[u].append(v)
            inc[v].append(u)
    return out, inc


def _scc_pruning(n, edges):
    """Return forbidden arcs, or None if the SCC chain has a missing link."""
    out, inc = _graph(n, edges)
    root, groups = choose_root(out, inc, components_without_root(out, inc))
    component = [-1] * n
    for i, nodes in enumerate(groups):
        for u in nodes:
            component[u] = i
    boundaries = [False] * (len(groups) + 1)
    forbidden = []
    for (u, v), x in edges.items():
        if x is False:
            continue
        a = component[u]
        b = len(groups) if v == root else component[v]
        if u == v or b - a not in (0, 1):
            forbidden.append((u, v))
        elif b != a:
            boundaries[b] = True
    return forbidden if all(boundaries) else None


FIXPOINT_MODES = ("single_pass", "fixpoint_bounded", "fixpoint")


def preprocess_fixpoint(
    n, edges, *, strategy="fixpoint", max_rounds=4, filter_domains, _origins=None
):
    """Return (n, residual_edges, original_units, stats), or None if UNSAT.

    All modes run the same round: degree/alias/path propagation + strong
    bridges, matching support, SCC-chain pruning, degree propagation and
    contraction. Stop at a fixpoint or the specified round limit. Each round
    starts with only unresolved arcs, except the very first input round.
    No SAT calls. n == 0 denotes an entirely forced tour.
    """
    if strategy not in FIXPOINT_MODES:
        raise ValueError(f"Unknown fixpoint strategy: {strategy}")
    if not isinstance(max_rounds, int) or isinstance(max_rounds, bool) or max_rounds < 1:
        raise ValueError("max_rounds must be a positive integer")
    limit = (
        1 if strategy == "single_pass" else max_rounds if strategy == "fixpoint_bounded" else None
    )
    if n < 2:
        raise ValueError("Fixpoint preprocessing requires at least two vertices")
    units = {}
    history = []
    original_n, original_m = n, len(edges)
    converged = False
    edges = dict(edges)

    def apply_result(result):
        if result is None:
            return None
        reduced, new_units, stats = result
        for x in new_units:
            if -x in units:
                raise AssertionError("Conflicting inferred original selectors")
            units[x] = None
        return reduced, stats

    while True:
        before_n, before_m = n, sum(x is not False for x in edges.values())
        before_units = len(units)
        result = apply_result(preprocess(n, edges, strategy="bridges"))
        if result is None:
            return None
        edges, bridge_stats = result
        domains, _ = _graph(n, edges)
        supported = filter_domains([row.copy() for row in domains])
        if supported is None:
            return None
        matching_forbidden = []
        for u, (row, keep) in enumerate(zip(domains, supported)):
            keep = set(keep)
            matching_forbidden.extend((u, v) for v in row if v not in keep)
        if matching_forbidden:
            result = apply_result(preprocess(n, edges, forbidden=matching_forbidden))
            if result is None:
                return None
            edges, _ = result
        scc_forbidden = _scc_pruning(n, edges)
        if scc_forbidden is None:
            return None
        if scc_forbidden:
            result = apply_result(preprocess(n, edges, forbidden=scc_forbidden))
            if result is None:
                return None
            edges, _ = result
        n, edges, _ = contract_forced_paths(n, edges, origins=_origins)
        history.append(
            dict(
                round=len(history) + 1,
                vertices_before=before_n,
                arcs_before=before_m,
                vertices_after=n,
                arcs_after=len(edges),
                matching_pruned=len(matching_forbidden),
                scc_pruned=len(scc_forbidden),
                strong_bridges=bridge_stats["strong_bridges"],
                new_units=len(units) - before_units,
            )
        )
        # Every nonterminal changing round reduces vertex count or available
        # arcs. Contraction never creates new edges. No unknown selector
        # can become fixed without removing a competing arc or a vertex.
        if n == 0 or (n == before_n and len(edges) == before_m and len(units) == before_units):
            converged = True
            break
        if limit is not None and len(history) >= limit:
            break
    return (
        n,
        edges,
        tuple(units),
        dict(
            rounds=len(history),
            converged=converged,
            original_vertices=original_n,
            original_arcs=original_m,
            residual_vertices=n,
            residual_arcs=len(edges),
            forced_literals=len(units),
            matching_pruned=sum(h["matching_pruned"] for h in history),
            scc_pruned=sum(h["scc_pruned"] for h in history),
            history=history,
        ),
    )


def preprocess_fixpoint_model(model, n, edges, **kwargs):
    """Model adapter: preserve actual Literal objects even after contraction."""
    dims = {e: x if isinstance(x, bool) else model._lit_to_dimacs(x) for e, x in edges.items()}
    origins = {e: e for e in edges}
    result = preprocess_fixpoint(n, dims, _origins=origins, **kwargs)
    if result is None:
        return None
    k, reduced, units, stats = result
    return k, {e: edges[origins[e]] for e in reduced}, [(x,) for x in units], stats


PREPROCESS_MODES = (
    "none",
    "degree",
    "bridges",
    "degree_contract",
    "bridges_contract",
    *FIXPOINT_MODES,
)


def prepare_circuit(model, n, edges, *, filter_domains, strategy="fixpoint_bounded", max_rounds=4):
    """Return (n, edges, local_unit_rows, stats), or None for UNSAT.

    n == 0 means a fully forced valid tour, never an empty input graph.
    Caller must include all returned rows in its own ClauseGroup, including
    when n == 0. No original selector is replaced in the model itself.
    """
    if strategy not in PREPROCESS_MODES:
        raise ValueError(f"Unknown preprocessing strategy: {strategy}")
    if not isinstance(max_rounds, int) or isinstance(max_rounds, bool) or max_rounds < 1:
        raise ValueError("max_rounds must be a positive integer")
    if strategy == "none":
        return n, edges, [], {"converged": False, "rounds": 0}
    if strategy in FIXPOINT_MODES:
        return preprocess_fixpoint_model(
            model, n, edges, strategy=strategy, max_rounds=max_rounds, filter_domains=filter_domains
        )
    contract = strategy.endswith("_contract")
    result = preprocess_model(
        model, n, edges, strategy=strategy.removesuffix("_contract") if contract else strategy
    )
    if result is None:
        return None
    reduced, rows, stats = result
    if contract:
        n, reduced, contraction = contract_forced_paths(n, reduced)
        stats.update(contraction)
    stats.update(converged=False, rounds=1)
    return n, reduced, rows, stats

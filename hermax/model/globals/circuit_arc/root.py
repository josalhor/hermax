"""Exact MCN root selection, guarded fast path + private linear fallback.

Paudel, Georgiadis, Italiano, Computing Critical Nodes in Directed Graphs,
ALENEX 2017, DOI 10.1137/1.9781611974768.4. Complexity O(n+m) in the
word-RAM model, conditional on the static-tree backend bound. No SAT calls.
Graph inputs use dense vertex IDs and consistent forward/reverse adjacency.
"""

from .linear_graph import (
    _buckets as _strict_buckets,
    _dominators as _strict_dominators,
    _loop_nesting as _strict_loop_nesting,
    dominators_from_buckets as _strict_dominators_from_buckets,
)

DEFAULT_WORK_FACTOR = 8


def _cost(k):
    return k * (k - 1) if k >= 3 else 0


def _dfs(graph, root=0):
    """DFS parent, preorder, postorder (all reachable vertices)."""
    parent = [-2] * len(graph)
    parent[root] = -1
    order = [root]
    finished = []
    stack = [(root, iter(graph[root]))]
    while stack:
        u, it = stack[-1]
        v = next(it, None)
        if v is None:
            finished.append(u)
            stack.pop()
        elif parent[v] == -2:
            parent[v] = u
            order.append(v)
            stack.append((v, iter(graph[v])))
    return parent, order, finished


def _components(graph, reverse, excluded=-1):
    """Iterative Kosaraju, topological order, optionally skip a vertex."""
    n = len(graph)
    seen = bytearray(n)
    if excluded >= 0:
        seen[excluded] = 1
    finished = []
    for u in range(n):
        if seen[u]:
            continue
        seen[u] = 1
        stack = [(u, iter(graph[u]))]
        while stack:
            v, it = stack[-1]
            w = next(it, None)
            if w is None:
                stack.pop()
                finished.append(v)
            elif not seen[w]:
                seen[w] = 1
                stack.append((w, iter(graph[w])))
    seen = bytearray(n)
    if excluded >= 0:
        seen[excluded] = 1
    result = []
    for u in reversed(finished):
        if seen[u]:
            continue
        group = [u]
        seen[u] = 1
        for v in group:
            for w in reverse[v]:
                if not seen[w]:
                    seen[w] = 1
                    group.append(w)
        result.append(group)
    return result


def _tree(parent, root=0):
    """Children, preorder, preorder position, subtree size."""
    n = len(parent)
    children = [[] for _ in range(n)]
    for u, p in enumerate(parent):
        if p >= 0:
            children[p].append(u)
    order = []
    stack = [root]
    while stack:
        u = stack.pop()
        order.append(u)
        stack.extend(reversed(children[u]))
    if len(order) != n:
        raise ValueError("Expected a tree spanning the SCC")
    position = [0] * n
    size = [1] * n
    for i, u in enumerate(order):
        position[u] = i
    for u in reversed(order[1:]):
        size[parent[u]] += size[u]
    return children, order, position, size


def _descendant_values(d, h, hsize, order):
    """MCN DescendantValues: weighted bundle differences on D."""
    total = [0] * len(d)
    for v in order[1:]:
        weight = _cost(hsize[v])
        total[d[v]] += weight
        stop = d[h[v]]
        if stop >= 0:
            total[stop] -= weight
    for v in reversed(order[1:]):
        total[d[v]] += total[v]
    return total


def _common_values(d, dr, h, hsize, dt, rt):
    """MCN CommonDescendantValues, linear tree traversal variant.

    Each forward bundle contributes to the common dominators of v that
    lie inside that bundle. By the paper's bundle lemma they form a
    contiguous path in Q, the forest of mutually reversed dominator
    edges. Resolve its endpoints without sorting, using active DFS
    child and Q-component tip arrays. Accumulate both SCC costs and
    vertex counts via path differences on Q.
    """
    children, order, _, _ = dt
    _, _, rpos, rsize = rt
    n = len(d)
    q = [-1] * n
    qid = [0] * n
    for v in order:
        p = d[v]
        if p >= 0 and dr[p] == v:
            q[v] = p
            qid[v] = qid[p]
        else:
            qid[v] = v
    active_child = [-1] * (n + 1)  # index -1 is dummy parent of root
    tip = [-1] * n
    costs = [0] * n
    counts = [0] * n
    stack = [(0, False, -1)]
    while stack:
        v, exit_event, old = stack.pop()
        p = d[v]
        group = qid[v]
        if exit_event:
            tip[group] = old
            active_child[p] = -1
            continue
        active_child[p] = v
        if p >= 0:
            w = active_child[d[h[v]]]
            # Exclude v itself; common ancestors must be proper.
            if w >= 0 and w != v and rpos[w] < rpos[v] < rpos[w] + rsize[w]:
                z = tip[qid[w]]
                assert z >= 0
                size = hsize[v]
                weight = _cost(size)
                counts[z] += size
                costs[z] += weight
                stop = q[w]
                if stop >= 0:
                    counts[stop] -= size
                    costs[stop] -= weight
        old = tip[group]
        tip[group] = v
        stack.append((v, True, old))
        stack.extend((c, False, -1) for c in reversed(children[v]))
    for v in reversed(order):
        p = q[v]
        if p >= 0:
            counts[p] += counts[v]
            costs[p] += costs[v]
    return counts, costs


def _strict_scores(graph, reverse):
    """Exact cost of deleting each vertex from a strongly connected graph."""
    n = len(graph)
    if n <= 3:
        return [0] * n
    dfs = _dfs(graph)
    rdf = _dfs(reverse)
    buckets = _strict_buckets(graph, reverse, *dfs)
    rbuckets = _strict_buckets(reverse, graph, *rdf)
    d = _strict_dominators_from_buckets(reverse, *dfs[:2], buckets)
    dr = _strict_dominators_from_buckets(graph, *rdf[:2], rbuckets)
    # If both dominator trees are stars, no non-root vertex is an SAP.
    # Only the DFS start can improve the score; avoid both loop trees.
    if all(p <= 0 for p in d) and all(p <= 0 for p in dr):
        scores = [_cost(n - 1)] * n
        scores[0] = sum(_cost(len(g)) for g in _components(graph, reverse, 0))
        return scores
    h = _strict_loop_nesting(graph, reverse, *dfs, buckets=buckets)
    hr = _strict_loop_nesting(reverse, graph, *rdf, buckets=rbuckets)
    dt = _tree(d)
    rt = _tree(dr)
    hsize = _tree(h)[3]
    hrsize = _tree(hr)[3]
    f = _descendant_values(d, h, hsize, dt[1])
    fr = _descendant_values(dr, hr, hrsize, rt[1])
    common_n, common_f = _common_values(d, dr, h, hsize, dt, rt)
    scores = [0] * n
    for v in range(n):
        # Remaining SCC containing DFS root, if any.
        outside = n - dt[3][v] - rt[3][v] + common_n[v] + 1
        scores[v] = f[v] + fr[v] - common_f[v] + _cost(outside)
        assert 0 <= outside <= n - 1 and scores[v] >= 0
    return scores


def _dominators(reverse, parent, order, budget=None):
    """Simple LT, with cheap unlinked/one-link cases and flat buckets."""
    n = len(parent)
    semi = [-1] * n
    for i, u in enumerate(order):
        semi[u] = i
    label = list(range(n))
    ancestor = [-1] * n
    idom = [-1] * n
    bucket = [-1] * n
    link = [-1] * n
    path = []

    def evaluate(v):
        nonlocal budget
        a = ancestor[v]
        if a < 0 or ancestor[a] < 0:
            return label[v]
        x = v
        while ancestor[a] >= 0:
            path.append(x)
            x = a
            a = ancestor[x]
        if budget is not None:
            budget -= len(path)
            if budget < 0:
                raise _BudgetExceeded
        while path:
            x = path.pop()
            a = ancestor[x]
            la = label[a]
            if semi[la] < semi[label[x]]:
                label[x] = la
            ancestor[x] = ancestor[a]
        return label[v]

    for w in reversed(order[1:]):
        best = semi[w]
        for v in reverse[w]:
            sv = semi[v]
            if sv < 0:
                continue
            if ancestor[v] >= 0:
                sv = semi[evaluate(v)]
            if sv < best:
                best = sv
        semi[w] = best
        s = order[best]
        link[w] = bucket[s]
        bucket[s] = w
        p = parent[w]
        ancestor[w] = p
        v = bucket[p]
        bucket[p] = -1
        while v >= 0:
            u = evaluate(v)
            idom[v] = u if semi[u] < semi[v] else p
            v = link[v]
    for w in order[1:]:
        if idom[w] != order[semi[w]]:
            idom[w] = idom[idom[w]]
    return idom


class _BudgetExceeded(Exception):
    pass


class _TreeLinks:
    """Simple parent-link forest; only links along a known DFS tree.

    Path halving is cheap. When a budget is specified, count the actual
    number of pointer hops and stop before superlinear work accumulates.
    """

    __slots__ = ("rep", "budget")

    def __init__(self, n, budget=None):
        self.rep = list(range(n))
        self.budget = budget

    def find(self, v):
        rep = self.rep
        # Most queries are already roots or one hop away.
        p = rep[v]
        if p == v:
            return v
        if rep[p] == p:
            return p
        start = v
        hops = 0
        while rep[p] != p:
            p = rep[p]
            rep[v] = p
            v = p
            p = rep[v]
            hops += 1
        rep[start] = p
        if self.budget is not None:
            self.budget -= hops
            if self.budget < 0:
                raise _BudgetExceeded
        return p


def _loop_nesting(graph, reverse, parent, order, finished, budget=None):
    """Only back/cross arcs matter; a reached descendant brings its
    entire DFS-tree path to the current loop root with it.

    Back arcs activate at their head; cross arcs at their LCA.
    Skip offline LCA entirely if no cross arcs exist. Only tree links
    are needed, so no union-by-size or logical-head arrays.
    """
    n = len(parent)
    pre = [-1] * n
    post = [-1] * n
    for i, v in enumerate(order):
        pre[v] = i
    for i, v in enumerate(finished):
        post[v] = i
    back = [[] for _ in range(n)]
    cross = [None] * n
    any_cross = False
    for a in order:
        pa, fa = pre[a], post[a]
        for b in graph[a]:
            if pre[b] >= pa:  # forward arc or self-loop
                continue
            if post[b] > fa:
                back[b].append(a)
            else:
                if cross[a] is None:
                    cross[a] = []
                cross[a].append(b)
                any_cross = True
    buckets = [None] * n if any_cross else None
    if any_cross:
        uf = _TreeLinks(n, budget)
        find, rep = uf.find, uf.rep
        for a in finished:
            if cross[a]:
                for b in cross[a]:
                    lca = find(b)
                    if buckets[lca] is None:
                        buckets[lca] = []
                    buckets[lca].append((a, b))
            p = parent[a]
            if p >= 0:
                rep[a] = p
    uf = _TreeLinks(n, budget)
    find, rep = uf.find, uf.rep
    pending = [[] for _ in range(n)] if any_cross else None
    h = [-1] * n
    for u in reversed(order):
        work = back[u]
        if any_cross:
            if buckets[u]:
                for a, b in buckets[u]:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        pending[rb].append(ra)
            work.extend(pending[u])
            pending[u].clear()
        while work:
            v = find(work.pop())
            while v != u:
                h[v] = u
                if any_cross:
                    work.extend(pending[v])
                    pending[v].clear()
                p = find(parent[v])
                rep[v] = p
                v = p
    return h


def _symmetric(graph, reverse):
    """Linear, deterministic symmetry check, even with repeated arcs.

    Ordered rows are compared using Python's built-in list comparison.
    Only differently ordered rows require marking. No hashing needed.
    """
    marks = None
    for u, (a, b) in enumerate(zip(graph, reverse)):
        if len(a) != len(b):
            return False
        if a == b:
            continue
        if marks is None:
            marks = [0] * len(graph)
        stamp = u + 1
        distinct = 0
        for v in a:
            if marks[v] != stamp:
                marks[v] = stamp
                distinct += 1
        for v in b:
            if marks[v] == stamp:
                marks[v] = -stamp
                distinct -= 1
            elif marks[v] != -stamp:
                return False
        if distinct:
            return False
    return True


def _undirected_scores(graph, dfs):
    """Tarjan lowlink deletion scores for a connected symmetric digraph."""
    parent, order, finished = dfs
    n = len(graph)
    pre = [0] * n
    for i, v in enumerate(order):
        pre[v] = i
    low = pre.copy()
    size = [1] * n
    cuts = [0] * n
    score = [0] * n
    for v in finished:
        lv = low[v]
        for w in graph[v]:
            if pre[w] < lv:
                lv = pre[w]
        p = parent[v]
        if p >= 0:
            size[p] += size[v]
            if lv >= pre[p]:
                k = size[v]
                cuts[p] += k
                score[p] += _cost(k)
            if lv < low[p]:
                low[p] = lv
        score[v] += _cost(n - 1 - cuts[v])
    return score


def _strong_scores(graph, reverse, dfs=None, rdf=None, base=None, work_factor=DEFAULT_WORK_FACTOR):
    n = len(graph)
    if n <= 3:
        return [0] * n
    if dfs is None:
        dfs = _dfs(graph)
    if _symmetric(graph, reverse):
        return _undirected_scores(graph, dfs)
    if rdf is None:
        rdf = _dfs(reverse)
    budget = work_factor * (n + sum(map(len, graph)))
    try:
        d = _dominators(reverse, *dfs[:2], budget=budget)
        dr = _dominators(graph, *rdf[:2], budget=budget)
    except _BudgetExceeded:
        return _strict_scores(graph, reverse)
    # Non-root SAPs are exactly the nontrivial dominators in either tree.
    # If few exist, bounded SCC recomputation avoids all loop-tree work.
    candidates = []
    for parents in (d, dr):
        for p in parents:
            if p > 0 and p not in candidates:
                candidates.append(p)
                if len(candidates) > 2:
                    break
        if len(candidates) > 2:
            break
    if len(candidates) <= 2:
        scores = [_cost(n - 1)] * n
        scores[0] = sum(
            _cost(len(g)) for g in (base if base is not None else _components(graph, reverse, 0))
        )
        for v in candidates:
            scores[v] = sum(_cost(len(g)) for g in _components(graph, reverse, v))
        return scores
    try:
        h = _loop_nesting(graph, reverse, *dfs, budget=budget)
        hr = _loop_nesting(reverse, graph, *rdf, budget=budget)
    except _BudgetExceeded:
        return _strict_scores(graph, reverse)
    dt = _tree(d)
    rt = _tree(dr)
    # In a loop-nesting tree, parents precede children in DFS preorder.
    hs, hrs = [1] * n, [1] * n
    for v in reversed(dfs[1][1:]):
        hs[h[v]] += hs[v]
    for v in reversed(rdf[1][1:]):
        hrs[hr[v]] += hrs[v]
    f = _descendant_values(d, h, hs, dt[1])
    fr = _descendant_values(dr, hr, hrs, rt[1])
    common_n, common_f = _common_values(d, dr, h, hs, dt, rt)
    return [
        f[v] + fr[v] - common_f[v] + _cost(n - dt[3][v] - rt[3][v] + common_n[v] + 1)
        for v in range(n)
    ]


def _root_scores(outgoing, incoming, *, work_factor=DEFAULT_WORK_FACTOR):
    if len(outgoing) <= 3:
        return [0] * len(outgoing)
    dfs = _dfs(outgoing)
    if len(dfs[1]) == len(outgoing):
        if _symmetric(outgoing, incoming):
            return _undirected_scores(outgoing, dfs)
        rdf = _dfs(incoming)
        if len(rdf[1]) == len(outgoing):
            return _strong_scores(outgoing, incoming, dfs, rdf, work_factor=work_factor)
    groups = _components(outgoing, incoming)
    total = sum(_cost(len(g)) for g in groups)
    n = len(outgoing)
    scores = [total] * n
    local = [-1] * n
    for group in groups:
        k = len(group)
        if k <= 3:
            for v in group:
                scores[v] = total - _cost(k)
            continue
        for i, v in enumerate(group):
            local[v] = i
        out = [[local[w] for w in outgoing[v] if local[w] >= 0] for v in group]
        inc = [[local[w] for w in incoming[v] if local[w] >= 0] for v in group]
        values = _strong_scores(out, inc, work_factor=work_factor)
        for v, value in zip(group, values):
            scores[v] = total - _cost(k) + value
            local[v] = -1
    return scores


def _choose_root_impl(outgoing, incoming, components, *, work_factor=DEFAULT_WORK_FACTOR):
    if not any(len(c) >= 3 for c in components):
        return 0, components
    n = len(outgoing)
    dfs = _dfs(outgoing)
    if len(dfs[1]) == n:
        if _symmetric(outgoing, incoming):
            scores = _undirected_scores(outgoing, dfs)
        else:
            rdf = _dfs(incoming)
            if len(rdf[1]) == n:
                scores = _strong_scores(
                    outgoing, incoming, dfs, rdf, components, work_factor=work_factor
                )
            else:
                scores = _root_scores(outgoing, incoming, work_factor=work_factor)
    else:
        scores = _root_scores(outgoing, incoming, work_factor=work_factor)
    root = min(range(n), key=scores.__getitem__)
    return root, components if root == 0 else _components(outgoing, incoming, root)


def components_without_root(outgoing, incoming, root=0):
    """Return SCCs in topological order, excluding root (None excludes none)."""
    return _components(outgoing, incoming, -1 if root is None else root)


def rank_budget(components):
    return sum(_cost(len(group)) for group in components)


def root_scores(outgoing, incoming):
    """Exact original rank-variable budget for deleting each vertex."""
    return _root_scores(outgoing, incoming)


def choose_root(outgoing, incoming, components):
    """Drop-in selector; components must be SCCs of G minus vertex 0."""
    return _choose_root_impl(outgoing, incoming, components)


def dominators(reverse, parent, order):
    """Guarded dominators for strong-bridge detection."""
    budget = DEFAULT_WORK_FACTOR * (len(parent) + sum(map(len, reverse)))
    try:
        return _dominators(reverse, parent, order, budget=budget)
    except _BudgetExceeded:
        return _strict_dominators(reverse, parent, order)

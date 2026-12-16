"""Linear word-RAM graph primitives using static DFS-tree contractions.

Dominator algorithm: Fraczak et al. (2013), Algorithm GD, version 2,
https://arxiv.org/abs/1310.2118. Loop nesting uses DFS-subtree contraction.
Both use a static-tree link/find structure, including for offline LCA.
"""

from .static_tree import StaticTree


def _buckets(graph, reverse, parent, order, finished):
    n = len(parent)
    uf = StaticTree(parent, order)
    done = bytearray(n)
    buckets = [[] for _ in range(n)]
    for u in finished:
        for v in graph[u]:
            if done[v]:
                buckets[uf.find(v)].append((u, v))
        for v in reverse[u]:
            if done[v]:
                buckets[uf.find(v)].append((v, u))
        done[u] = 1
        if parent[u] >= 0:
            uf.link(u)
    return buckets


def _loop_nesting(graph, reverse, parent, order, finished, buckets=None):
    if buckets is None:
        buckets = _buckets(graph, reverse, parent, order, finished)
    n = len(parent)
    uf = StaticTree(parent, order)
    pending = [[] for _ in range(n)]
    h = [-1] * n
    for u in reversed(order):
        for a, b in buckets[u]:
            ra, rb = uf.find(a), uf.find(b)
            if ra != rb:
                pending[rb].append(a)
        work = pending[u]
        while work:
            v = uf.find(work.pop())
            # Every tree ancestor between v and u belongs to this loop.
            while v != u:
                h[v] = u
                work.extend(pending[v])
                pending[v].clear()
                p = uf.find(parent[v])
                uf.link(v)
                v = p
    return h


class _Bags:
    """Disjoint singly linked lists with O(1) append, pop and splice."""

    def __init__(self, n):
        self.head = [-1] * n
        self.tail = [-1] * n
        self.value = []
        self.next = []

    def push(self, u, v):
        i = len(self.value)
        self.value.append(v)
        self.next.append(self.head[u])
        if self.head[u] < 0:
            self.tail[u] = i
        self.head[u] = i

    def pop(self, u):
        i = self.head[u]
        self.head[u] = self.next[i]
        if self.head[u] < 0:
            self.tail[u] = -1
        return self.value[i]

    def merge(self, dst, src):
        if self.head[src] < 0:
            return
        assert dst != src
        if self.head[dst] < 0:
            self.head[dst] = self.head[src]
        else:
            self.next[self.tail[dst]] = self.head[src]
        self.tail[dst] = self.tail[src]
        self.head[src] = self.tail[src] = -1


def dominators_from_buckets(reverse, parent, order, buckets):
    n = len(parent)
    uf = StaticTree(parent, order)
    incoming, outgoing, same = _Bags(n), _Bags(n), _Bags(n)
    total = [0] * n
    for v in order:
        total[v] = sum(parent[x] != -2 for x in reverse[v] if x != v)
        same.push(v, v)
    added = [0] * n
    d = [-1] * n
    for u in reversed(order):
        for a, b in buckets[u]:
            x, y = uf.find(a), uf.find(b)
            outgoing.push(x, b)
            incoming.push(y, a)
            added[y] += 1
        while outgoing.head[u] >= 0:
            v = uf.find(outgoing.pop(u))
            if v == u:
                continue
            total[v] -= 1
            added[v] -= 1
            if total[v] == 0:
                x = uf.find(parent[v])
                if x == u:
                    while same.head[v] >= 0:
                        d[same.pop(v)] = u
                else:
                    same.merge(x, v)
                uf.link(v)
                outgoing.merge(x, v)
        while incoming.head[u] >= 0:
            v = uf.find(incoming.pop(u))
            while v != u:
                same.merge(u, v)
                x = uf.find(parent[v])
                uf.link(v)
                incoming.merge(x, v)
                outgoing.merge(x, v)
                total[x] += total[v]
                added[x] += added[v]
                v = x
        total[u] -= added[u]
        added[u] = 0
    return d


def _dominators(reverse, parent, order):
    # The historical private API supplies only incoming arcs and DFS preorder.
    # Reverse preorder is bottom-up but LCA needs actual DFS postorder.
    n = len(parent)
    graph = [[] for _ in range(n)]
    children = [[] for _ in range(n)]
    for v in order:
        for u in reverse[v]:
            if parent[u] != -2:
                graph[u].append(v)
        if parent[v] >= 0:
            children[parent[v]].append(v)
    # A DFS preorder plus parent uniquely determines postorder.
    stack = [(order[0], False)]
    finished = []
    while stack:
        u, exit = stack.pop()
        if exit:
            finished.append(u)
        else:
            stack.append((u, True))
            stack.extend((v, False) for v in reversed(children[u]))
    buckets = _buckets(graph, reverse, parent, order, finished)
    return dominators_from_buckets(reverse, parent, order, buckets)

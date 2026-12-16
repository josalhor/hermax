"""Static-tree link/find: O(n+q) word-RAM time, O(n) space.

Only link(v,parent[v]) is permitted; find(v) returns the highest member
of v's component. Microcomponents have < b=ceil(log2(n+1)) vertices.
Macro vertices are separators, at most 1+n/b. Micro ancestor masks give
constant-time local queries. Each macro edge has < b intermediate nodes;
watch lists therefore have O(n) total length. Macro edges are joined only
once their entire underlying path is linked. Union by size and path
compression on k macro vertices costs O(q+k log k)=O(q+n).
Masks and indices fit in O(log n)-bit RAM words. Python is a reference
implementation of this word-RAM algorithm, not a bit-complexity claim.
"""


class StaticTree:
    def __init__(self, parent, order):
        n = len(parent)
        b = max(1, len(order).bit_length())
        residual = [1] * n
        macro = [-1] * n
        nodes = []
        root = order[0]
        for v in reversed(order):
            if residual[v] >= b or v == root:
                macro[v] = len(nodes)
                nodes.append(v)
            else:
                residual[parent[v]] += residual[v]
        k = len(nodes)
        self.parent = parent
        self.macro = macro
        self.nodes = nodes
        self.mp = list(range(k))
        self.ms = [1] * k
        self.top = list(range(k))
        self.up = [-1] * k
        self.left = [1] * k
        self.live = bytearray([1]) * k
        self.watch = [[] for _ in range(n)]
        self.group = [-1] * n
        self.anchor = [-1] * n
        self.bit = [0] * n
        self.mask = [0] * n
        self.members = []
        self.active = []
        for v in order:
            p = parent[v]
            j = macro[v]
            if j >= 0:
                if p >= 0:
                    a = p
                    while macro[a] < 0:
                        self.watch[a].append(j)
                        self.left[j] += 1
                        a = parent[a]
                    self.up[j] = macro[a]
                continue
            if macro[p] >= 0:
                g = len(self.members)
                self.members.append([])
                self.active.append(0)
                self.anchor[v] = macro[p]
                mask = 0
            else:
                g = self.group[p]
                self.anchor[v] = self.anchor[p]
                mask = self.mask[p]
            bit = 1 << len(self.members[g])
            self.members[g].append(v)
            self.group[v] = g
            self.bit[v] = bit
            self.mask[v] = mask | bit
            self.active[g] |= bit

    def _rep(self, j):
        p = self.mp
        r = j
        while p[r] != r:
            r = p[r]
        while p[j] != j:
            nxt = p[j]
            p[j] = r
            j = nxt
        return r

    def _release(self, j):
        self.left[j] -= 1
        if self.left[j]:
            return
        a, b = self._rep(j), self._rep(self.up[j])
        top = self.top[b]
        if self.ms[a] > self.ms[b]:
            a, b = b, a
        self.mp[a] = b
        self.ms[b] += self.ms[a]
        self.top[b] = top

    def link(self, v):
        j = self.macro[v]
        if j >= 0:
            assert self.live[j] and self.up[j] >= 0
            self.live[j] = 0
            self._release(j)
        else:
            g = self.group[v]
            assert self.active[g] & self.bit[v]
            self.active[g] ^= self.bit[v]
            for j in self.watch[v]:
                self._release(j)

    def find(self, v):
        j = self.macro[v]
        if j < 0:
            g = self.group[v]
            bits = self.active[g] & self.mask[v]
            if bits:
                return self.members[g][bits.bit_length() - 1]
            j = self.anchor[v]
        j = self.top[self._rep(j)]
        v = self.nodes[j]
        if self.live[j]:
            return v
        # A linked top macro has an incomplete path to the next macro.
        p = self.parent[v]
        g = self.group[p]
        bits = self.active[g] & self.mask[p]
        assert bits
        return self.members[g][bits.bit_length() - 1]

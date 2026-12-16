"""Deterministic original FIFO counter emission, all delta operations."""

from collections import deque
import random

import pytest
import hermax_pycard as native


class Reference:
    def __init__(self, lits, k, top):
        self.top = top
        self.clauses = []
        self.root = self.build(lits, k + 1)

    def alloc(self, n):
        out = list(range(self.top + 1, self.top + n + 1))
        self.top += n
        return out

    def emit(self, t, cap):
        old = len(t[0])
        cap = min(t[1], cap)
        if cap <= old:
            return
        a, b = t[2][0], t[3][0]
        t[0].extend(self.alloc(cap - old))
        for j in range(old, min(cap, len(b))):
            self.clauses.append([-b[j], t[0][j]])
        for i in range(old, min(cap, len(a))):
            self.clauses.append([-a[i], t[0][i]])
        for i in range(1, min(cap, len(a)) + 1):
            for j in range(max(1, old - i + 1), min(cap - i, len(b)) + 1):
                self.clauses.append([-a[i - 1], -b[j - 1], t[0][i + j - 1]])

    def build(self, lits, cap):
        q = deque([[v], 1, None, None] for v in lits)
        while len(q) > 1:
            a, b = q.popleft(), q.popleft()
            t = [[], a[1] + b[1], a, b]
            self.emit(t, cap)
            q.append(t)
        return q[0]

    def increase(self, t, cap):
        if min(t[1], cap) <= len(t[0]):
            return
        self.increase(t[2], cap)
        self.increase(t[3], cap)
        self.emit(t, cap)

    def join(self, a, b, cap):
        self.increase(a, cap)
        self.increase(b, cap)
        t = [[], a[1] + b[1], a, b]
        self.emit(t, cap)
        return t


@pytest.mark.parametrize("packed", [False, True])
def test_exact_deltas(packed):
    def method(op):
        return getattr(native, ("_itot_" + op + "_packed") if packed else ("itot_" + op))

    rng = random.Random(480)
    for _ in range(180):
        n = rng.randrange(2, 81)
        lits = [rng.choice((-1, 1)) * rng.randint(1, n) for _ in range(n)]
        first = rng.randrange(1, min(n, 7) + 1)
        k = rng.randrange(first + 1)
        ref = Reference(lits[:first], k, n)
        t, cs, rhs, top = method("new")(lits[:first], k, n, 0)
        assert list(map(list, cs)) == ref.clauses and rhs == ref.root[0] and top == ref.top
        used = first
        try:
            while used < n:
                if rng.randrange(2):
                    k = rng.randrange(k, n + 1)
                    floor = ref.top + rng.randrange(8)
                    ref.top = floor
                    ref.clauses = []
                    ref.increase(ref.root, k + 1)
                    cs, rhs, top = method("inc")(t, k, floor, 0)
                    assert (
                        list(map(list, cs)) == ref.clauses and rhs == ref.root[0] and top == ref.top
                    )
                batch = lits[used : used + rng.randrange(1, min(9, n - used) + 1)]
                k = max(k, rng.randrange(used + len(batch) + 1))
                ref.clauses = []
                if rng.randrange(2):
                    other = ref.build(batch, k + 1)
                    ref.root = ref.join(ref.root, other, k + 1)
                    t, cs, rhs, top = method("ext")(t, batch, k, top, 0)
                else:
                    other = ref.build(batch, k + 1)
                    b, bcs, brhs, btop = method("new")(batch, k, top, 0)
                    assert (
                        list(map(list, bcs)) == ref.clauses and brhs == other[0] and btop == ref.top
                    )
                    ref.clauses = []
                    ref.root = ref.join(ref.root, other, k + 1)
                    t, cs, rhs, top = method("mrg")(t, b, k, btop, 0)
                    native.itot_del(b)
                assert list(map(list, cs)) == ref.clauses and rhs == ref.root[0] and top == ref.top
                used += len(batch)
            ref.clauses = []
            ref.increase(ref.root, n)
            cs, rhs, top = method("inc")(t, n, top, 0)
            assert list(map(list, cs)) == ref.clauses and rhs == ref.root[0] and top == ref.top
        finally:
            native.itot_del(t)

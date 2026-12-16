"""Stable-ID direct order emission. Cost calculation does not expand ranges."""

from dataclasses import dataclass
from .planner import edge


@dataclass(frozen=True, slots=True)
class Ladder:
    lb: int
    ub: int
    start: int  # id of [x>=lb+1], zero is valid ONLY for singleton domain

    def threshold(self, k):
        if not self.lb < k <= self.ub:
            raise ValueError("threshold is constant")
        if self.start <= 0:
            raise ValueError("invalid literal ID")
        return self.start + k - self.lb - 1

    def bounds(self, d):
        if not self.lb <= d.lo <= d.hi <= self.ub:
            raise ValueError("invalid effective interval")
        if d.lo > self.lb:
            yield (self.threshold(d.lo),)
        if d.hi < self.ub:
            yield (-self.threshold(d.hi + 1),)


def order_rows(row, ladders, effective=None):
    """Existing direct-order formula, optionally under explicit effective bounds.
    Caller must enforce Ladder.bounds for every effective domain used here.
    """
    u, v, w = edge(row)
    x, y = ladders[v], ladders[u]
    effective = effective or {}
    dx, dy = effective.get(v), effective.get(u)
    a, b = (x.lb, x.ub) if dx is None else (dx.lo, dx.hi)
    c, d = (y.lb, y.ub) if dy is None else (dy.lo, dy.hi)
    if b <= c + w:
        return
    if a > d + w:
        yield ()
        return
    if a > c + w:
        yield (y.threshold(a - w),)
    for k in range(max(a, c + w) + 1, min(b, d + w) + 1):
        yield (-x.threshold(k), y.threshold(k - w))
    if b > d + w:
        yield (-x.threshold(d + w + 1),)

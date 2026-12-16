"""Bounded exact retained-witness redundancy checks.

Only matching ranges and equality row span are considered. No inferred domain
or pending projected equation is used as a premise unless its original
enforcement is independently retained. Integer-inconsistent residuals are
never treated as equality certificates.
"""

from .engine import Row, Exhausted
from .kernels import (
    bounded_equality, covers_bounds, intersect_bounds, reduce_equality,
)


def prune(entries, keep, history, budget=20000, support=128, bits=256):
    mask = list(keep)
    ranges = {}
    basis = {}
    work = skips = 0
    exhausted = False

    def tick(n):
        nonlocal work
        if work + n > budget:
            raise Exhausted
        work += n

    def reduce(r):
        if not r.eq or not bounded_equality(r, support, bits):
            return None
        return reduce_equality(Row, r, basis, support, bits, tick)

    def learn(r, residual):
        ranges[r.a] = intersect_bounds(*ranges.get(r.a, (None, None)), r.lo, r.hi)
        if residual is not None and residual.eq and residual.a:
            basis[residual.a[0][0]] = residual

    try:
        for e in history:
            tick(1 + len(e.row.a))
            if e.hard:
                learn(e.row, reduce(e.row))

        # Labeled/native and direct-order rows are protected by this pass.
        for k, e in enumerate(entries):
            tick(1 + len(e.row.a))
            if mask[k] and e.hard and (e.order or e.label):
                learn(e.row, reduce(e.row))

        # Only previously retained witnesses can justify removing a row.
        for k, e in enumerate(entries):
            tick(1 + len(e.row.a))
            if not mask[k] or not e.hard or e.order or e.label:
                continue
            r = e.row
            if covers_bounds(*ranges.get(r.a, (None, None)), r.lo, r.hi):
                mask[k] = False
                skips += 1
                continue
            residual = reduce(r)
            if residual is not None and residual.eq and not residual.a and residual.lo == 0:
                mask[k] = False
                skips += 1
                continue
            learn(r, residual)
    except Exhausted:
        exhausted = True
    return tuple(mask), dict(
        affine_removed=skips, affine_work=work, affine_budget_exit=int(exhausted)
    )

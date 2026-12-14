"""Bounded exact retained-witness redundancy checks, not a solver.

Only identical linear forms and linear equality row-span are considered.
No pending inferred domain or projected equation is used as a premise.
Rational elimination is capped by operation count, support and bit length.
Semantic equivalence does NOT imply UP preservation for general PB encodings.
"""

from fractions import Fraction


def prune(entries, keep, history, budget=20000, support=128, bits=256):
    mask = list(keep)
    ranges = {}
    basis = {}
    work = 0
    skips = 0
    exhausted = False

    def add_range(r):
        a, b = ranges.get(r.a, (None, None))
        if r.lo is not None:
            a = r.lo if a is None else max(a, r.lo)
        if r.hi is not None:
            b = r.hi if b is None else min(b, r.hi)
        ranges[r.a] = (a, b)

    def covered(r):
        a, b = ranges.get(r.a, (None, None))
        return (r.lo is None or a is not None and a >= r.lo) and (
            r.hi is None or b is not None and b <= r.hi
        )

    def small(v):
        return v.numerator.bit_length() <= bits and v.denominator.bit_length() <= bits

    def reduce(r):
        nonlocal work, exhausted
        if not r.eq or len(r.a) > support or exhausted:
            return None
        if any(abs(a).bit_length() > bits for _, a in r.a) or abs(r.lo).bit_length() > bits:
            return None
        a = {i: Fraction(v) for i, v in r.a}
        b = Fraction(r.lo)
        while a:
            i = min(a)
            q = basis.get(i)
            if q is None:
                break
            c, d = q
            v = a[i]
            work += len(c) + len(a) + 1
            if work > budget:
                exhausted = True
                return None
            b -= v * d
            for j, w in c.items():
                k = a.get(j, 0) - v * w
                if k:
                    a[j] = k
                else:
                    a.pop(j, None)
            if len(a) > support or not small(b) or any(not small(v) for v in a.values()):
                return None
        return a, b

    def learn(r, result=None):
        add_range(r)
        q = reduce(r) if result is None else result
        if q is None:
            return
        a, b = q
        if not a:
            return
        i = min(a)
        v = a[i]
        a = {j: w / v for j, w in a.items()}
        b /= v
        if small(b) and all(small(v) for v in a.values()):
            basis[i] = (a, b)

    for e in history:
        if e.hard:
            learn(e.row)
    # Native normalized queue stays intact, so it is an independently retained witness.
    for k, e in enumerate(entries):
        if mask[k] and e.hard and (e.order or e.label == "native_deferred_pb"):
            learn(e.row)
    for k, e in enumerate(entries):
        if not mask[k] or not e.hard or e.order or e.label == "native_deferred_pb":
            continue
        r = e.row
        if covered(r):
            mask[k] = False
            skips += 1
            continue
        q = reduce(r)
        if q is not None and not q[0] and not q[1]:
            mask[k] = False
            skips += 1
            continue
        learn(r, q)
    return tuple(mask), dict(
        affine_removed=skips, affine_work=work, affine_budget_exit=int(exhausted)
    )

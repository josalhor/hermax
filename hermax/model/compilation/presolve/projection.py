"""Bounded dual equality projection (row-space certificates).

Given A*x + B*y = b, eliminate analysis-only atoms y by finding multipliers
lambda with lambda^T B = 0. The number of multiplier variables is the number
of source equations, rather than the number of literal/indicator atoms.
No solver, new SAT variables, or case splitting. Original equations remain.
"""

from collections import defaultdict
from fractions import Fraction

from .engine import Row, coeff, Exhausted
from .kernels import bounded_equality, reduce_equality
from math import lcm


def project_equalities(
    rows, internal, *, work_limit=400000, support_cap=128, bits=128, output_cap=16
):
    internal = set(internal)
    if not internal:
        return [], dict(work=0, exhausted=False, skipped=0, free=0)
    rows = [r for r in rows if r.eq]
    columns = defaultdict(list)
    active = set()
    work = 0
    basis = {}
    skipped = 0
    for k, r in enumerate(rows):
        if work + len(r.a) > work_limit:
            return [], dict(work=work, exhausted=True, skipped=0)
        work += len(r.a)
        for i, v in r.a:
            if i in internal:
                columns[i].append((k, v))
                active.add(k)
    if not active:
        return [], dict(work=work, exhausted=False, skipped=0, free=0)

    def tick(n):
        nonlocal work
        if work + n > work_limit:
            raise Exhausted
        work += n

    try:
        for i, c in sorted(columns.items(), key=lambda z: (len(z[1]), z[0])):
            row = reduce_equality(Row, Row.make(c, 0, 0), basis,
                                  support_cap, bits, tick)
            if row is None:
                skipped += 1
            elif row.a:
                if bounded_equality(row, support_cap, bits):
                    basis[row.a[0][0]] = row
                else:
                    skipped += 1
    except Exhausted:
        return [], dict(work=work, exhausted=True, skipped=skipped)
    # An equation with no internal columns is already in the main engine.
    # Its nullspace vector is just itself; do not spend a projection slot on it.
    free = [i for i in sorted(active) if i not in basis]
    out = []
    seen = set()
    for f in free[:output_cap]:
        weights = {f: Fraction(1)}
        valid = True
        for i, equation in sorted(basis.items(), reverse=True):
            q = equation.a
            if work + len(q) > work_limit:
                return out, dict(work=work, exhausted=True, skipped=skipped, free=len(free))
            work += len(q)
            v = -sum((weights.get(j, 0) * b for j, b in q[1:]), Fraction(0)) / q[0][1]
            if v:
                if max(v.numerator.bit_length(), v.denominator.bit_length()) > bits:
                    valid = False
                    break
                weights[i] = v
        if not valid:
            continue
        mul = lcm(*(x.denominator for x in weights.values()))
        if mul.bit_length() > bits:
            continue
        lam = {k: int(w * mul) for k, w in weights.items()}
        a = defaultdict(int)
        b = 0
        for k, w in lam.items():
            r = rows[k]
            if work + len(r.a) > work_limit:
                return out, dict(work=work, exhausted=True, skipped=skipped, free=len(free))
            work += len(r.a)
            for i, v in r.a:
                a[i] += w * v
            b += w * r.lo
        a = coeff(a)
        # Critical: verify cancellation even if incomplete elimination skipped columns.
        if any(i in internal for i, v in a):
            continue
        r = Row.make(a, b, b)
        if not r.a and r.holds([]):
            continue
        if r not in seen:
            out.append((r, lam))
            seen.add(r)
    return out, dict(work=work, exhausted=False, skipped=skipped, free=len(free))

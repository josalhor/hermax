"""Exact arithmetic kernels. No solver or compiled dependency.

These helpers preserve the reference pivot order, per-rational coefficient
caps, and abstract work accounting; they do not choose new deduction rules.
"""

from math import gcd


def remember(cache, key, value, cap):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > cap:
        cache.popitem(last=False)


def eliminate(row_type, r, q, a, b):
    # Divide multipliers by their common factor before cancellation. The
    # resulting normalized row (including integral rounding) is unchanged.
    g = gcd(a, b)
    a //= g
    b //= g
    terms = {i: v * b for i, v in r.a}
    for i, v in q.a:
        terms[i] = terms.get(i, 0) - v * a
    rhs = b * r.lo - a * q.lo
    # Row.make does not normalize a constant row; preserve its original
    # RHS and bit-cap behavior exactly.
    if not any(terms.values()):
        rhs *= g
    return row_type.make(terms, rhs, rhs)


def reduce_query(a, basis, support, bits, tick):
    """Return (sorted/unsorted immutable terms, constant, positive denominator)
    or None on the original support/bit cap. Budget exceptions propagate.
    The basis has increasing pivot IDs (echelon order), including rejected
    backward reductions. Intermediate rational limits match Fraction exactly.
    """
    p = dict(a)
    c = 0
    d = 1
    last = None
    while True:
        i = min((i for i in p if i in basis and (last is None or i > last)), default=None)
        if i is None:
            return tuple(p.items()), c, d
        last = i
        r = basis[i]
        tick(len(r.a) + len(p))
        b = r.a[0][1]
        v = p[i]
        g = gcd(v, b)
        scale = b // g
        v //= g
        if scale != 1:
            p = {j: x * scale for j, x in p.items()}
            c *= scale
            d *= scale
        c += v * r.lo
        for j, x in r.a:
            z = p.get(j, 0) - v * x
            if z:
                p[j] = z
            else:
                p.pop(j, None)
        if len(p) > support:
            return None
        # A shared denominator can be wider than every individual reduced
        # denominator. Test the original individual Fraction caps exactly.
        g = gcd(d, c)
        for x in p.values():
            if g == 1:
                break
            g = gcd(g, x)
        if g > 1:
            d //= g
            c //= g
            p = {j: x // g for j, x in p.items()}
        if (
            d.bit_length() > bits
            or abs(c).bit_length() > bits
            or any(abs(x).bit_length() > bits for x in p.values())
        ):
            for x in (*p.values(), c):
                g = gcd(x, d)
                if max((x // g).bit_length(), (d // g).bit_length()) > bits:
                    return None


def other_gcds(terms, column=1):
    """Yield only columns whose complementary coefficient GCD exceeds one.

    Two unit coefficients make every complementary GCD one; one unit means
    only that column can have a nontrivial congruence. General rows retain the
    prefix/suffix algorithm and original column order.
    """
    n = len(terms)
    if n < 2:
        return
    unit = -1
    for k, t in enumerate(terms):
        if abs(t[column]) == 1:
            if unit >= 0:
                return
            unit = k
    if unit >= 0:
        g = 0
        for k, t in enumerate(terms):
            if k != unit:
                g = gcd(g, t[column])
                if g == 1:
                    return
        if g > 1:
            yield unit, g
        return
    pre = [0] * (n + 1)
    suf = [0] * (n + 1)
    for k, t in enumerate(terms):
        pre[k + 1] = gcd(pre[k], t[column])
    for k in range(n - 1, -1, -1):
        suf[k] = gcd(suf[k + 1], terms[k][column])
    for k in range(n):
        g = gcd(pre[k], suf[k + 1])
        if g > 1:
            yield k, g

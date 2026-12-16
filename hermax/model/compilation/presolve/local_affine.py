"""Local integer arithmetic simplification, without inferred premises or SAT IDs."""


def simplify_affine(terms, op, rhs):
    """Terms are (owner ID, nonzero coefficient, declared lower, upper).

    Return a constant truth, a smaller inequality (terms, comparator, rhs),
    or None. Owners must be distinct. Orient inequalities as a covering sum
    of nonnegative integer ranks before clipping coefficients to its demand.
    """
    lo = sum(min(a * l, a * u) for _, a, l, u in terms)
    hi = sum(max(a * l, a * u) for _, a, l, u in terms)
    if op in ("==", "!="):
        if rhs < lo or rhs > hi:
            return op == "!="
        if lo == hi:
            return op == "=="
        return None

    if op in (">=", ">"):
        sign = 1
        demand = rhs + (op == ">") - lo
    else:
        sign = -1
        demand = hi - rhs + (op == "<")
    if demand <= 0:
        return True
    if demand > hi - lo:
        return False
    if not any(l < u and abs(a) > demand for _, a, l, u in terms):
        return None

    # Each nonzero rank contributes at least its coefficient. A coefficient
    # exceeding the entire demand can be reduced to the demand itself.
    reduced = []
    base = 0
    for i, a, l, u in terms:
        c = min(abs(a), demand) * (1 if a > 0 else -1) if l < u else a
        reduced.append((i, c))
        base += min(sign * c * l, sign * c * u)
    return tuple(reduced), ">=" if sign == 1 else "<=", sign * (base + demand)

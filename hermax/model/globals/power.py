"""Exact integer preimages of constant power comparisons."""
from math import isqrt
from operator import eq, ge, gt, le, lt, ne

from ..expressions import _deferred_constant_constraint


_COMPARISONS = {"==": eq, "!=": ne, ">=": ge, ">": gt, "<=": le, "<": lt}


def _floor_root(value, exponent):
    if exponent == 1 or value < 2:
        return value
    if exponent == 2:
        return isqrt(value)
    if exponent >= value.bit_length():
        return 1
    lo, hi = 1, 1 << ((value.bit_length() + exponent - 1) // exponent)
    while hi - lo > 1:
        middle = (lo + hi) // 2
        if middle**exponent <= value:
            lo = middle
        else:
            hi = middle
    return lo


def compare_power(source, exponent, op, value):
    model = source._model
    if not exponent:
        return _deferred_constant_constraint(model, _COMPARISONS[op](1, value))
    if exponent == 1:
        return _COMPARISONS[op](source, value)
    if op in ("==", "!="):
        root = _floor_root(abs(value), exponent)
        exact = root**exponent == abs(value)
        if exponent % 2:
            values = [root if value >= 0 else -root] if exact else []
        else:
            values = [-root, root] if exact and value >= 0 else []
        if op == "==":
            return source.is_in(values)
        # Membership's negative encoder forbids its corresponding value runs.
        membership = source.is_in(values)
        return membership.implies(model._get_bool_constant_literal(False))

    check_at_least = op in (">=", ">")
    threshold = value + (op in (">", "<="))
    if exponent % 2:
        previous = threshold - 1
        if previous < 0:
            root = _floor_root(-previous, exponent)
            root = -root - (root**exponent != -previous)
        else:
            root = _floor_root(previous, exponent)
        return source >= root + 1 if check_at_least else source <= root
    if threshold <= 0:
        return _deferred_constant_constraint(model, check_at_least)
    root = _floor_root(threshold - 1, exponent)
    return source.forbid_interval(-root, root) if check_at_least else source.in_range(-root, root)

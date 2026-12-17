"""Exact integer preimages of constant power comparisons."""

from itertools import groupby
from math import isqrt
from operator import eq, ge, gt, le, lt, ne

from ..expressions import ClauseGroup, _deferred_constant_constraint
from .common import _defer_global, _physical_value


_COMPARISONS = {"==": eq, "!=": ne, ">=": ge, ">": gt, "<=": le, "<": lt}


def materialize_power(source, exponent, lo, hi):
    """Define binary result bits from runs of input values on small domains."""
    model = source._model
    threshold = model._binary_min_domain
    width = (hi - lo).bit_length()
    if (
        exponent < 3
        or threshold is None
        or hi - lo + 1 < threshold
        or source.ub - source.lb >= 32
        or width > 96
    ):
        return None

    out = model.int(model._reserve_name(None), lo, hi)

    def definition():
        x, y = _physical_value(source), _physical_value(out)
        values = [value**exponent for value in range(x.lb, x.ub + 1)]
        # A hard constraint may have narrowed the result. Exclude inputs
        # whose exact power cannot be represented, even for a fixed result.
        rows = [
            x.forbid_value(v).dimacs
            for v, power in zip(range(x.lb, x.ub + 1), values)
            if not y.lb <= power <= y.ub
        ]
        offsets = [power - y.lb for power in values]
        cuts = {}
        for j, bit in enumerate(y._get_binary_view()):
            states = ((value >> j) & 1 for value in offsets)
            start = x.lb
            for on, run in groupby(states):
                end = start + sum(1 for _ in run)
                row = [bit if on else -bit]
                for boundary, sign in ((start, -1), (end, 1)):
                    if x.lb < boundary <= x.ub:
                        if boundary not in cuts:
                            cuts[boundary] = model._lit_to_dimacs(x >= boundary)
                        row.append(sign * cuts[boundary])
                rows.append(tuple(row))
                start = end
        return ClauseGroup._from_dimacs_trusted(model, rows)

    model.__iand__(_defer_global(model, definition))
    return out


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

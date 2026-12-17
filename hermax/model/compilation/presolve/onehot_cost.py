"""Exact objective reduction from already asserted signed exactly-one groups."""

from .kernels import subtract_terms


def shift_onehot_cost(coefficients, offset, containing, *, work=30000):
    """Shift nonnegative integer costs, visiting each incident group once.

    The group index supplies full, permanent EO groups, not AMO projections.
    A group with a missing or zero-cost member cannot be shifted. Each shift
    preserves the cost on every hard model and removes at least one cost term.
    """
    costs = dict(coefficients)
    shifts = 0
    for lit in coefficients:
        for group in containing(lit):
            work -= 1
            if work < 0:
                return {i: c for i, c in costs.items() if c}, offset, shifts
            # Only the first member processes the group. If it is absent from
            # the objective, the group could not have been shifted anyway.
            if len(group) < 2 or group[0] != lit:
                continue
            work -= len(group)
            if work < 0:
                return {i: c for i, c in costs.items() if c}, offset, shifts
            k = min(costs.get(i, 0) for i in group)
            if k <= 0:
                continue
            subtract_terms(costs, ((i, 1) for i in group), k)
            offset += k
            shifts += 1
    return {i: c for i, c in costs.items() if c}, offset, shifts

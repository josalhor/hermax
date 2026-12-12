"""Inverse permutations and equality constraints with exceptions."""

from numbers import Integral

from .._circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, _BooleanComposition
from .common import _and_indicator, _defined, _excluded, _flatten, _group, _integer_items, _or_indicator
from .counting import _prefer_value_columns, nvalue


def inverse(model, forward, reverse):
    forward = _integer_items(model, forward)
    reverse = _integer_items(model, reverse)
    if len(forward) != len(reverse):
        raise ValueError("Inverse arrays must have the same length.")
    size = len(forward)
    required, channels = [], []
    for sources, targets in ((forward, reverse), (reverse, forward)):
        for i, source in enumerate(sources):
            lo, hi = max(0, source.lb), min(size - 1, source.ub)
            if lo > hi:
                return _group(model, [False])
            if source.lb < lo:
                required.append(source >= lo)
            if source.ub > hi:
                required.append(source <= hi)
            for j in range(lo, hi + 1):
                chosen = source == j
                target = targets[j]
                if not target.lb <= i <= target.ub:
                    required.append(~chosen)
                elif sources is forward:
                    channels.append((chosen, target == i))

    def positive():
        parts = list(required)
        for chosen, match in channels:
            parts.extend((Clause(model, [~chosen, match]), Clause(model, [chosen, ~match])))
        return _flatten(model, parts)

    def violation():
        # A channel fails exactly when the two selections disagree.
        bad = [~lit for lit in required]
        with ExactCircuit(model, shared=True) as circuit:
            for a, b in channels:
                mismatch = circuit.xor2(a, b)
                if mismatch is True:
                    return Clause(model, [model._get_bool_constant_literal(True)])
                if mismatch is not False:
                    bad.append(mismatch)
        return Clause(model, bad)

    return _BooleanComposition(
        model, positive, lambda: model._as_clausegroup(violation()),
        iff_builder=lambda flag: violation().iff(~flag),
    )


def all_different_except(model, items, excluded=(0,)):
    items = _integer_items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError('Excluded values must be integers.')
    excluded = set(map(int, excluded))
    parts = []
    if any(x._binary_primary for x in items) or sum(x.ub-x.lb+1 for x in items) > 4*len(items)**2:
        for i, x in enumerate(items[:-1]):
            excluded_x = _excluded(model, x, excluded)
            for y in items[i+1:]:
                # Equal pairs are allowed only at an excluded value.
                parts.append((x != y).only_if(~excluded_x))
    else:
        columns = {}
        for x in items:
            for value in range(x.lb, x.ub+1):
                if value not in excluded:
                    columns.setdefault(value, []).append(x)
        parts.extend(sum(x == v for x in owners) <= 1 for v, owners in columns.items() if len(owners)>1)
    return _group(model, parts)


def all_equal_except(model, items, excluded=(0,)):
    items = _integer_items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError('Excluded values must be integers.')
    if len(items) < 2:
        return ClauseGroup(model, [])
    excluded_values = set(map(int, excluded))
    if not any(x.lb <= v <= x.ub for x in items for v in excluded_values):
        return model.all_equal(items)

    # A representative is cheap for hard enforcement. Build it only if
    # needed, since exact occurrence columns can encode both polarities.
    def positive():
        representative = model.int(model._reserve_name(None),
                                   min(x.lb for x in items), max(x.ub for x in items))
        parts = []
        for x in items:
            matches = [x == v for v in excluded_values if x.lb <= v <= x.ub]
            if (len(matches) == 1 and not x._binary_primary and not representative._binary_primary
                    and x.lb == representative.lb and x.ub == representative.ub and x.lb < x.ub
                    and (x.lb in excluded_values or x.ub in excluded_values)):
                # For an excluded endpoint the opposite order implication
                # holds unconditionally. The endpoint bit is the guard.
                if x.lb in excluded_values:
                    parts.extend((x <= representative, (x >= representative).only_if(x > x.lb)))
                else:
                    parts.extend((x >= representative, (x <= representative).only_if(x < x.ub)))
                continue
            equal = x == representative
            if matches:
                equal = equal.only_if(~_or_indicator(model, matches))
            parts.append(equal)
        return _flatten(model, parts)

    if _prefer_value_columns(items):
        def count():
            return nvalue(model, items, excluded_values)

        return _BooleanComposition(
            model, positive, lambda: (count() >= 2).clauses(),
            iff_builder=lambda flag: (count() <= 1).iff(flag),
        )

    def negative():
        witnesses = []
        included = [~_excluded(model, x, excluded_values)
                    if any(x.lb <= v <= x.ub for v in excluded_values) else None for x in items]
        for i, x in enumerate(items):
            for j in range(i + 1, len(items)):
                different = _defined(model, x != items[j])
                left, right = included[i], included[j]
                if left is not None and right is not None:
                    different = _defined(model, left & right & different)
                elif left is not None or right is not None:
                    different = _and_indicator(model, left if left is not None else right, different)
                witnesses.append(different)
        return _flatten(model, [Clause(model, witnesses)])
    return _BooleanComposition(model, positive, negative)

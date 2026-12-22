"""Inverse permutations and equality constraints with exceptions."""

from numbers import Integral

from ..compilation.circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, PBExpr, _BooleanComposition
from .all_different import _supported_intervals, _intersections, _intersects_values, filter_domains
from .common import (
    _and_indicator,
    _defined,
    _excluded,
    _flatten,
    _group,
    _integer_items,
    _or_indicator,
    _physical_value,
    _defer_global,
    _permutation_facts,
)
from .counting import _prefer_value_columns, nvalue
from ..compilation.presolve.native_metadata import GlobalFacts
from ..compilation.presolve.kernels import Cardinality


def all_equal(model, items):
    items = _integer_items(model, items)

    rows = tuple(PBExpr.from_item(a) == b for a, b in zip(items, items[1:]))
    return _defer_global(
        model, lambda: _lower_all_equal(model, items), facts=GlobalFacts(rows=rows, exact=True)
    )


def _lower_all_equal(model, items):
    items = tuple(map(_physical_value, items))
    if len(items) < 2:
        return _group(model, ())
    lo, hi = max(x.lb for x in items), min(x.ub for x in items)
    if lo > hi:
        return _group(model, (False,))
    original = _group(model, (a == b for a, b in zip(items, items[1:])))
    if (
        len(items) < 3
        or len({id(x) for x in items}) != len(items)
        or any(x._binary_primary or x._is_view for x in items)
    ):
        return original
    bounds = sum(int(x.lb < lo) + int(x.ub > hi) for x in items)
    if not bounds:
        return original
    original_size = sum(
        2 * (min(a.ub, b.ub) - max(a.lb, b.lb)) + int(a.lb != b.lb) + int(a.ub != b.ub)
        for a, b in zip(items, items[1:])
    )
    if bounds + 2 * (len(items) - 1) * (hi - lo) >= original_size:
        return original

    def positive():
        rows = []
        previous = None
        for x in items:
            ids = x._threshold_ids()
            if x.lb < lo:
                rows.append((ids[lo - x.lb - 1],))
            if x.ub > hi:
                rows.append((-ids[hi - x.lb],))
            current = ids[lo - x.lb : hi - x.lb]
            if previous is not None:
                for a, b in zip(previous, current):
                    rows.extend(((-a, b), (a, -b)))
            previous = current
        return ClauseGroup._from_dimacs_trusted(model, rows)

    return _BooleanComposition(
        model, positive, lambda: _flatten(model, [~original]), iff_builder=original.iff
    )


def inverse(model, forward, reverse):
    forward = _integer_items(model, forward)
    reverse = _integer_items(model, reverse)
    if len(forward) != len(reverse):
        raise ValueError("Inverse arrays must have the same length.")

    a, b = _permutation_facts(forward), _permutation_facts(reverse)
    return _defer_global(
        model,
        lambda: _lower_inverse(model, forward, reverse),
        facts=GlobalFacts(a.rows + b.rows, a.relations + b.relations),
    )


def _lower_inverse(model, forward, reverse):
    forward, reverse = tuple(map(_physical_value, forward)), tuple(map(_physical_value, reverse))
    size = len(forward)
    # Only mutually possible edges can participate in a permutation.
    rows = [
        [j for j in range(max(0, x.lb), min(size, x.ub + 1)) if reverse[j].lb <= i <= reverse[j].ub]
        for i, x in enumerate(forward)
    ]
    supported = filter_domains(rows)
    if supported is None:
        return _group(model, [False])
    transpose = [[] for _ in reverse]
    channels = []
    for i, row in enumerate(supported):
        for j in row:
            transpose[j].append(i)
            if len(row) > 1:
                channels.append((forward[i] == j, reverse[j] == i))

    required = []
    for sources, domains in ((forward, supported), (reverse, transpose)):
        for x, kept in zip(sources, domains):
            if len(kept) == 1:
                if x.lb != x.ub:
                    required.append(x == kept[0])
                continue
            if x.lb < kept[0]:
                required.append(x >= kept[0])
            if x.ub > kept[-1]:
                required.append(x <= kept[-1])
            for a, b in zip(kept, kept[1:]):
                required.extend(~(x == v) for v in range(a + 1, b))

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
        model,
        positive,
        lambda: model._as_clausegroup(violation()),
        iff_builder=lambda flag: violation().iff(~flag),
    )


def all_different_except(model, items, excluded=(0,)):
    items = _integer_items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError("Excluded values must be integers.")
    excluded = frozenset(map(int, excluded))

    # Values outside the declared domain cannot activate the exception.
    ordered = sorted(excluded)
    mandatory = tuple(x for x in items if not _intersects_values(ordered, x.lb, x.ub))

    relations = ((mandatory, None),) if len(mandatory) >= 2 else ()
    if len(mandatory) < len(items) and len(items) <= 64:
        relations += ((items, Cardinality(tuple(ordered), counted=False)),)
    return _defer_global(
        model,
        lambda: _lower_all_different_except(model, items, excluded),
        facts=GlobalFacts(relations=relations),
    )


def _lower_all_different_except(model, items, excluded):
    items = tuple(map(_physical_value, items))
    parts = []
    unique = {}
    repeated = set()
    for x in items:
        if id(x) in unique:
            repeated.add(id(x))
        unique[id(x)] = x
    ordered = sorted(excluded)
    for key in repeated:
        x = unique.pop(key)
        if not _intersects_values(ordered, x.lb, x.ub):
            return _group(model, [False])
        parts.append(_excluded(model, x, excluded))
    items = tuple(unique.values())
    supported = _supported_intervals(items, excluded)
    if supported is None:
        return _group(model, [False])
    for x, runs in zip(items, supported):
        if runs != [(x.lb, x.ub)]:
            parts.append(x._allowed_runs(runs))
    if (
        any(x._binary_primary for x in items)
        or sum(x.ub - x.lb + 1 for x in items) > 4 * len(items) ** 2
    ):
        for i, x in enumerate(items[:-1]):
            guard = None
            for j in range(i + 1, len(items)):
                if not any(
                    b - a + 1 > len(excluded) or any(v not in excluded for v in range(a, b + 1))
                    for a, b in _intersections(supported[i], supported[j])
                ):
                    continue
                if guard is None:
                    guard = ~_excluded(model, x, excluded)
                parts.append((x != items[j]).only_if(guard))
    else:
        columns = {}
        for x, runs in zip(items, supported):
            for lo, hi in runs:
                for value in range(lo, hi + 1):
                    if value not in excluded:
                        columns.setdefault(value, []).append(x)
        parts.extend(
            sum(x == v for x in owners) <= 1 for v, owners in columns.items() if len(owners) > 1
        )
    return _group(model, parts)


def all_equal_except(model, items, excluded=(0,)):
    items = _integer_items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError("Excluded values must be integers.")
    if len(items) < 2:
        return ClauseGroup(model, [])
    excluded_values = frozenset(map(int, excluded))

    ordered = sorted(excluded_values)
    mandatory = tuple(x for x in items if not _intersects_values(ordered, x.lb, x.ub))
    rows = tuple(PBExpr.from_item(a) == b for a, b in zip(mandatory, mandatory[1:]))
    return _defer_global(
        model,
        lambda: _lower_all_equal_except(model, items, excluded_values),
        facts=GlobalFacts(rows=rows),
    )


def _lower_all_equal_except(model, items, excluded_values):
    items = tuple(map(_physical_value, items))
    ordered = sorted(excluded_values)
    if all(not _intersects_values(ordered, x.lb, x.ub) for x in items):
        return model.all_equal(items)

    # A representative is cheap for hard enforcement. Build it only if
    # needed, since exact occurrence columns can encode both polarities.
    def positive():
        representative = model.int(
            model._reserve_name(None), min(x.lb for x in items), max(x.ub for x in items)
        )
        parts = []
        for x in items:
            matches = [x == v for v in excluded_values if x.lb <= v <= x.ub]
            if (
                len(matches) == 1
                and not x._binary_primary
                and not representative._binary_primary
                and x.lb == representative.lb
                and x.ub == representative.ub
                and x.lb < x.ub
                and (x.lb in excluded_values or x.ub in excluded_values)
            ):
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
            model,
            positive,
            lambda: (count() >= 2)._compile_clauses(),
            iff_builder=lambda flag: (count() <= 1).iff(flag),
        )

    if len(items) >= 5 and all(x._binary_primary and x.lb == items[0].lb for x in items):

        def anchor(flag=None):
            # A violation has both an included match and an included mismatch.
            representative = model.int(
                model._reserve_name(None), items[0].lb, max(x.ub for x in items)
            )
            matches, differences = [], []
            for x in items:
                same = _defined(model, x == representative)
                included = ~_excluded(model, x, excluded_values)
                matches.append(_and_indicator(model, included, same))
                differences.append(_and_indicator(model, included, ~same))
            guard = [] if flag is None else [flag]
            parts = [Clause(model, guard + matches), Clause(model, guard + differences)]
            if flag is not None:
                parts.extend(Clause(model, [~flag, ~d]) for d in differences)
            return ClauseGroup(model, parts)

        return _BooleanComposition(model, positive, anchor, iff_builder=anchor)

    def negative():
        witnesses = []
        included = [
            ~_excluded(model, x, excluded_values)
            if _intersects_values(ordered, x.lb, x.ub)
            else None
            for x in items
        ]
        for i, x in enumerate(items):
            for j in range(i + 1, len(items)):
                different = _defined(model, x != items[j])
                left, right = included[i], included[j]
                if left is not None and right is not None:
                    different = _defined(model, left & right & different)
                elif left is not None or right is not None:
                    different = _and_indicator(
                        model, left if left is not None else right, different
                    )
                witnesses.append(different)
        return _flatten(model, [Clause(model, witnesses)])

    return _BooleanComposition(model, positive, negative)

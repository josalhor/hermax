"""Occurrence counts and distinct-value constraints."""

from bisect import bisect_left, bisect_right
from collections import Counter
from heapq import heappop, heappush

from ..compilation.circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, PBExpr, sum_expr
from ..variables import IntVar, _integer_runs
from ..compilation.presolve.kernels import allocation_support, occurrence_limits, Cardinality
from .common import _group, _integer_items, _values, _physical_value, _defer_global
from ..compilation.presolve.native_metadata import GlobalFacts


def count_equal(model, items, value):
    (target,) = _integer_items(model, (value,))
    terms = []
    # Range predicates can cost more than existing equality channels.
    # This heuristic must not observe representation bits or resolve aliases.
    group_fixed = type(target) is IntVar and not (
        target._binary_primary
        or target._eq_lits
        or target._lazy_predicates
        or target._offset_source is not None
    )
    fixed = Counter()
    for item in _integer_items(model, items):
        if item is target:
            terms.append(1)
        elif item.ub < target.lb or target.ub < item.lb:
            continue
        elif target.lb == target.ub:
            terms.append(1 if item.lb == item.ub else item == target.lb)
        elif item.lb == item.ub:
            if group_fixed:
                fixed[item.lb] += 1
            else:
                terms.append(target == item.lb)
        else:
            terms.append(item._eq_indicator(target))
    if fixed:
        # Values with the same frequency contribute the same weight.
        groups = {}
        for v, weight in fixed.items():
            groups.setdefault(weight, []).append(v)
        for weight, values in groups.items():
            for lo, hi in _integer_runs(sorted(values)):
                if lo == target.lb and hi == target.ub:
                    terms.append(weight)
                else:
                    terms.append(weight * target.in_range(lo, hi))
    return sum_expr(terms, PBExpr(model, []))


def among(model, items, values, *, backend):
    if backend not in ("auto", "threshold", "indicator"):
        raise ValueError("Unknown among backend.")
    if isinstance(values, range) and abs(values.step) == 1:
        if values.step > 0:
            lo, hi = values.start, values.stop - 1
        else:
            lo, hi = values.stop + 1, values.start
        runs = [(lo, hi)] if lo <= hi else []
    else:
        runs = _integer_runs(_values(values))
    ends = [hi for _, hi in runs]
    domains = {}
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        for item in _integer_items(model, items):
            bounds = item.lb, item.ub
            if bounds not in domains:
                start = bisect_left(ends, item.lb)
                stop = bisect_left(runs, (item.ub + 1,), lo=start)
                domains[bounds] = [
                    (max(lo, item.lb), min(hi, item.ub)) for lo, hi in runs[start:stop]
                ]
            clipped = domains[bounds]
            if not clipped:
                continue
            if clipped == [(item.lb, item.ub)]:
                terms.append(1)
            elif backend == "threshold":
                steps = {key: value for lo, hi in clipped for key, value in ((lo, 1), (hi + 1, 0))}
                terms.append(item.piecewise(base_value=0, steps=steps))
            else:
                terms.append(circuit.or_many(item.in_range(lo, hi) for lo, hi in clipped))
    return sum_expr(
        (int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, [])
    )


def gcc(model, items, values, occurrences, *, closed):
    items = _integer_items(model, items)
    values = tuple(values)
    domain = _values(values)
    occurrences = _integer_items(model, occurrences)
    if len(occurrences) != len(values):
        raise ValueError("GCC requires one occurrence per value.")

    # Open GCC is closed whenever the declared assignment domains
    # already cover only counted columns. No escape can be selected.
    def choices(x):
        return domain[bisect_left(domain, x.lb) : bisect_right(domain, x.ub)]

    # Counting the slice does not require copying its values for every item.
    mandatory = sum(
        bisect_right(domain, x.ub) - bisect_left(domain, x.lb) == x.ub - x.lb + 1 for x in items
    )
    closed = closed or mandatory == len(items)

    columns = {}
    rows = []
    size = len(items)
    for value, count in zip(values, occurrences):
        c = PBExpr.from_item(count)
        if value in columns:
            rows.append(c == columns[value])
            continue
        columns[value] = count
        if count.lb < 0:
            rows.append(c >= 0)
        if count.ub > size:
            rows.append(c <= size)
    total = sum_expr(columns.values(), PBExpr(model, []))
    rows.append(total == size if closed else total <= size)
    if not closed and mandatory:
        rows.append(total >= mandatory)

    relations = ()
    if items and len(items) <= 64 and len(columns) <= 256:
        relations = ((items + tuple(columns.values()), Cardinality(tuple(columns), closed=closed)),)
    if closed:
        # Count conservation also preserves every weighted moment of the items.
        rows.append(
            sum_expr(items, PBExpr(model, []))
            == sum_expr((v * c for v, c in columns.items()), PBExpr(model, []))
        )
    if closed and len(domain) <= 256:
        relations += tuple(
            ((x,), tuple((v,) for v in allowed))
            for x in items
            if type(x) is IntVar and not x._is_view and len(allowed := choices(x)) < x.ub - x.lb + 1
        )
    return _defer_global(
        model,
        lambda: _lower_gcc(model, items, values, domain, occurrences, closed),
        facts=GlobalFacts(tuple(rows), relations),
    )


def _lower_gcc(model, items, values, domain, occurrences, closed):
    items = tuple(map(_physical_value, items))
    occurrences = tuple(map(_physical_value, occurrences))
    # Repeated columns count the same value. Include it once in the closed sum.
    columns = {}
    parts = []
    for value, count in zip(values, occurrences):
        if value in columns:
            if count is not columns[value]:
                parts.append(count == columns[value])
        else:
            columns[value] = count
    occurrences = columns.values()
    size = len(items)
    limits = occurrence_limits(columns, ((c.lb, c.ub) for c in occurrences), size)
    if limits is None:
        return _group(model, [False])
    lower, upper = limits
    if closed and not sum(lower.values()) <= size <= sum(upper.values()) - upper[None]:
        return _group(model, [False])
    # An unrestricted escape column represents all uncounted values in open GCC.
    rows = []
    for x in items:
        row = domain[bisect_left(domain, x.lb) : bisect_right(domain, x.ub)]
        if not closed and len(row) < x.ub - x.lb + 1:
            row.append(None)
        rows.append(row)
    supported = allocation_support(rows, lower, upper)
    if supported is None:
        return _group(model, [False])

    terms = {v: [] for v in columns}
    for x, row, kept in zip(items, rows, supported):
        # Matching preserves the sorted order of the input columns.
        if None not in kept:
            if len(kept) < x.ub - x.lb + 1:
                parts.append(x._allowed_runs(_integer_runs(kept)))
        elif kept is not row:
            allowed = set(kept)
            rejected = _integer_runs(v for v in row if v not in allowed)
            parts.extend(x.forbid_interval(a, b) for a, b in rejected)
        for v in kept:
            if v is not None:
                terms[v].append(1 if len(kept) == 1 else x == v)
    for v, count in columns.items():
        parts.append(sum_expr(terms[v], PBExpr(model, [])) == count)
    return _group(model, parts)


def _prefer_value_columns(items):
    count = len(items)
    return count >= 4 and sum(x.ub - x.lb + 1 for x in items) <= max(
        4 * count, count * (count - 1) // 2
    )


def _prefer_nvalue_columns(items, excluded):
    """Choose the terms that give the count its tighter structural bound.

    Value columns have one term per value, pairwise indicators one per item.
    The smaller number of terms bounds the count without any search. Proving
    the other bound is a pigeonhole argument, so this matters more than size:
    on ladders with equal domains, columns need fewer clauses from four items
    on but are much slower when a count over many values is maximized.
    """
    values = 0
    last = None
    for lb, ub in sorted((x.lb, x.ub) for x in items):
        if last is not None:
            lb = max(lb, last + 1)
        if lb <= ub:
            values += ub - lb + 1 - sum(lb <= v <= ub for v in excluded)
            last = ub
        if values > len(items):
            return False
    return True


def nvalue_bounds(items, excluded):
    """Exact for independent intervals, safe bounds for correlated views."""
    mandatory, ranked = [], []
    for x in items:
        left, right = bisect_left(excluded, x.lb), bisect_right(excluded, x.ub)
        if left == right:
            mandatory.append(x)
        # Delete excluded positions from the ordered integer line.
        if x.lb - left <= x.ub - right:
            ranked.append((x.lb - left, x.ub - right))

    # A minimum hitting set also identifies mutually disjoint first occurrences.
    roots = set()
    last = None
    for x in sorted(mandatory, key=lambda x: x.ub):
        if last is None or x.lb > last:
            roots.add(id(x))
            last = x.ub

    # Match distinct positions to the earliest ending available intervals.
    ranked.sort(reverse=True)
    active = []
    upper = 0
    while ranked or active:
        if not active:
            position = ranked[-1][0]
        while ranked and ranked[-1][0] <= position:
            heappush(active, ranked.pop()[1])
        if heappop(active) >= position:
            upper += 1
            position += 1
    return roots, upper


def nvalue(model, items, excluded, *, columns=None):
    if columns is None:
        columns = _prefer_nvalue_columns(items, excluded)
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        if columns:
            occurrences = {}
            for item in items:
                for value in range(item.lb, item.ub + 1):
                    if value not in excluded:
                        occurrences.setdefault(value, []).append(
                            True if item.lb == item.ub else item == value
                        )
            terms.extend(circuit.or_many(column) for column in occurrences.values())
        else:
            distinct = []
            for item in items:
                matches = [item == value for value in excluded if item.lb <= value <= item.ub]
                matches.extend(
                    item._eq_indicator(other)
                    for other in distinct
                    if other.lb <= item.ub and item.lb <= other.ub
                )
                appeared = circuit.or_many(matches)
                terms.append(not appeared if isinstance(appeared, bool) else ~appeared)
                distinct.append(item)
    return sum_expr(
        (int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, [])
    )


def missing_value(model, items, lower):
    """A permutation fails iff some value is absent from every position."""
    missing = [model.fresh_internal_bool() for _ in items]
    clauses = [Clause(model, missing)]
    for x in items:
        for v in range(x.lb, x.ub + 1):
            # One-way witnesses avoid building an equality for every cell.
            atoms = x._exact_value_atoms(v)
            clauses.append(Clause(model, [~missing[v - lower], *(~a for a in atoms)]))
    return ClauseGroup(model, clauses)

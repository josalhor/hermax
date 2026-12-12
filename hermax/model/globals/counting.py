"""Occurrence counts and distinct-value constraints."""

from .._circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, PBExpr, sum_expr
from ..variables import _integer_runs
from .common import _defined, _group, _integer_items, _values


def count_equal(model, items, value):
    target, = _integer_items(model, (value,))
    terms = []
    for item in _integer_items(model, items):
        if item is target:
            terms.append(1)
        elif item.ub < target.lb or target.ub < item.lb:
            continue
        elif target.lb == target.ub:
            terms.append(1 if item.lb == item.ub else item == target.lb)
        elif item.lb == item.ub:
            terms.append(target == item.lb)
        else:
            terms.append(_defined(model, item == target))
    return sum_expr(terms, PBExpr(model, []))


def among(model, items, values, *, backend):
    if backend not in ("auto", "threshold", "indicator"):
        raise ValueError("Unknown among backend.")
    runs = _integer_runs(_values(values))
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        for item in _integer_items(model, items):
            clipped = [(max(lo, item.lb), min(hi, item.ub)) for lo, hi in runs
                       if lo <= item.ub and item.lb <= hi]
            if not clipped:
                continue
            if clipped == [(item.lb, item.ub)]:
                terms.append(1)
            elif backend == "threshold":
                steps = {key: value for lo, hi in clipped for key, value in ((lo, 1), (hi + 1, 0))}
                terms.append(item.piecewise(base_value=0, steps=steps))
            else:
                terms.append(circuit.or_many(item.in_range(lo, hi) for lo, hi in clipped))
    return sum_expr((int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, []))


def gcc(model, items, values, occurrences, *, closed):
    items = _integer_items(model, items)
    values = tuple(values)
    domain = _values(values)
    occurrences = _integer_items(model, occurrences)
    if len(occurrences) != len(values):
        raise ValueError("GCC requires one occurrence per value.")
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
    if any(count.ub < 0 or count.lb > size for count in occurrences):
        return _group(model, [False])
    if closed and not (sum(max(0, count.lb) for count in occurrences) <= size
                       <= sum(min(size, count.ub) for count in occurrences)):
        return _group(model, [False])
    parts.extend(count_equal(model, items, value) == count for value, count in columns.items())
    if closed:
        parts.extend(item.is_in(domain) for item in items)
    return _group(model, parts)


def _prefer_value_columns(items):
    count = len(items)
    return count >= 4 and sum(x.ub - x.lb + 1 for x in items) <= max(4 * count, count * (count - 1) // 2)


def nvalue(model, items, excluded):
    items = _integer_items(model, items)
    excluded = set(_values(excluded))
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        if _prefer_value_columns(items):
            columns = {}
            for item in items:
                for value in range(item.lb, item.ub + 1):
                    if value not in excluded:
                        columns.setdefault(value, []).append(True if item.lb == item.ub else item == value)
            terms.extend(circuit.or_many(column) for column in columns.values())
        else:
            seen = set()
            distinct = []
            for item in items:
                if id(item) in seen:
                    continue
                seen.add(id(item))
                matches = [item == value for value in excluded if item.lb <= value <= item.ub]
                matches.extend(_defined(model, item == other) for other in distinct
                               if other.lb <= item.ub and item.lb <= other.ub)
                appeared = circuit.or_many(matches)
                terms.append(not appeared if isinstance(appeared, bool) else ~appeared)
                distinct.append(item)
    return sum_expr((int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, []))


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

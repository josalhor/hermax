"""Exact lexicographic comparisons and immutable chain bounds."""

from hermax.internal.operation_cache import _Identity
from hermax.internal._clause_storage import ClauseStorage
from ..integer.thresholds import ThresholdLiterals
from ..integer.binary import order_relation, reify_order
from ..expressions import ClauseGroup, IntVar
from .common import _physical_value


def _order_indicator(model, left, right, offset=0):
    # left + offset <= right. Use the first requested polarity.
    left, right = _physical_value(left), _physical_value(right)
    if left is right:
        return offset <= 0
    if left.ub + offset <= right.lb:
        return True
    if left.lb + offset > right.ub:
        return False

    def define(out):
        if left._binary_primary and right._binary_primary:
            return reify_order(left, right, offset, out)
        return left._relop_intvar(right, "<=", offset).iff(out)

    key = ("integer_order_predicate", _Identity(left), _Identity(right), offset)
    dual = ("integer_order_predicate", _Identity(right), _Identity(left), 1 - offset)
    cached = model._definitions.lookup(dual)
    if cached is not None:
        return ~cached
    return model.canonical_internal_bool(key, definition=define)


def feasible_chain(rows, strict):
    """Greedily choose the least feasible row, relaxing aliases."""
    previous = [x.lb for x in rows[0]]
    for row in rows[1:]:
        pivot = None
        for i, x in enumerate(row):
            if x.ub > previous[i]:
                pivot = i
            if not x.lb <= previous[i] <= x.ub:
                break
        else:
            if not strict:
                continue
        if pivot is None:
            return False
        previous[pivot] = max(row[pivot].lb, previous[pivot] + 1)
        for i in range(pivot + 1, len(row)):
            previous[i] = row[i].lb
    return True


def _suffix(model, left, right, following):
    def definition(signal):
        if left._binary_primary and right._binary_primary and left.lb == right.lb:
            return order_relation(left, right, indicator=signal, tie=following)
        clauses = ClauseStorage()
        if model._semantic.active and all(
            type(x) is IntVar
            and not x._encoding_pending
            and not x._binary_primary
            and x._physical_integer() is x
            and isinstance(x._threshold_lits, ThresholdLiterals)
            for x in (left, right)
        ):
            # The suffix needs only guarded enforcement, not reifiable
            # comparison wrappers. Use the same four order relations in
            # the same order, retaining the existing ladder encoder.
            s, t = model._lit_to_dimacs(signal), model._lit_to_dimacs(following)
            for a, b, shift, guards in (
                (left, right, 0, (-s,)),
                (right, left, 0, (s,)),
                (left, right, -1, (-s, t)),
                (right, left, -1, (s, -t)),
            ):
                rows = a._ladder_order_implications(b, shift)._enforcement_rows()
                for guard in guards:
                    rows = rows.with_literal(guard)
                clauses.extend(rows)
            return ClauseGroup._from_dimacs_trusted(model, clauses)
        for term in (
            (left <= right).only_if(signal),
            (left >= right).only_if(~signal),
            (left < right).only_if(signal).only_if(~following),
            (left > right).only_if(~signal).only_if(following),
        ):
            clauses.extend(term._enforcement_rows())
        return ClauseGroup._from_dimacs_trusted(model, clauses)

    key = ("lex_suffix", _Identity(left), _Identity(right), model._lit_to_dimacs(following))
    return model.canonical_internal_bool(key, definition=definition)


def lex_indicator(model, left, right):
    """Strict suffix comparison. A tie inherits the following suffix."""
    left = tuple(x._physical_integer() if type(x) is IntVar else x for x in left)
    right = tuple(x._physical_integer() if type(x) is IntVar else x for x in right)
    following = False
    for a, b in zip(reversed(left), reversed(right)):
        if a is b or a.lb == a.ub == b.lb == b.ub:
            continue
        if a.ub < b.lb:
            following = True
        elif a.lb > b.ub:
            following = False
        elif isinstance(following, bool):
            following = _order_indicator(model, a, b, int(not following))
        else:
            following = _suffix(model, a, b, following)
    return model._get_bool_constant_literal(following) if isinstance(following, bool) else following


def increasing_rows(model, items, strict):
    """Propagate interval bounds before emitting the remaining ladder rows."""
    items = tuple(x._physical_integer() if type(x) is IntVar else x for x in items)
    delta = int(strict)
    lower = [x.lb for x in items]
    upper = [x.ub for x in items]
    for i in range(1, len(items)):
        lower[i] = max(lower[i], lower[i - 1] + delta)
    for i in range(len(items) - 2, -1, -1):
        upper[i] = min(upper[i], upper[i + 1] - delta)
    if any(a > b for a, b in zip(lower, upper)):
        return ClauseGroup._from_dimacs_trusted(model, [()])
    if any(x._binary_primary for x in items):
        return ClauseGroup(
            model,
            [
                row
                for a, b in zip(items, items[1:])
                for row in (a < b if strict else a <= b)._enforcement_rows()
            ],
        )

    rows = []
    previous = None
    for i, x in enumerate(items):
        ids = x._threshold_ids()
        if lower[i] > x.lb:
            rows.append((ids[lower[i] - x.lb - 1],))
        if upper[i] < x.ub:
            rows.append((-ids[upper[i] - x.lb],))
        if i and items[i - 1] is not x:
            prev = items[i - 1]
            for k in range(lower[i] + 1, upper[i - 1] + delta + 1):
                rows.append((-previous[k - delta - prev.lb - 1], ids[k - x.lb - 1]))
        elif i and strict:
            return ClauseGroup._from_dimacs_trusted(model, [()])
        previous = ids
    return ClauseGroup._from_dimacs_trusted(model, rows)

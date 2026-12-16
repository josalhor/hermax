"""One-pass reductions using a retained exact cardinality witness.

At either extremum of a positive weighted sum with exactly k selected
literals, all weights strictly below/above the cutoff are fixed. Otherwise
subtract the common minimum coefficient: fewer terms and smaller weights,
without adding any constraint or auxiliary variable at this boundary.
"""

from typing import NamedTuple


class Reduction(NamedTuple):
    clauses: tuple = ()
    residual: tuple | None = None  # (lits, weights, bound), same comparator


def plan_cardinality_extrema(entries, *, work=50_000):
    """Return index -> Reduction for normalized hard PBs.

    Entries are (index, PBItem, guarded). Every witness is a retained,
    unguarded exact cardinality over distinct variable IDs. The weighted
    support must match it exactly, possibly with every polarity reversed.
    No witness is rewritten, and unrecognized rows are retained.
    """
    counts = {}
    weighted = []
    replacements = {}
    for index, item, guarded in entries:
        if guarded:
            continue
        n = len(item.lits)
        work -= n + 1
        if work < 0:
            return replacements
        if item.is_cardinality:
            if item.cmp_op != "==" or not 0 < item.bound < n:
                continue
            if len({abs(lit) for lit in item.lits}) != n:
                continue
            support = frozenset(item.lits)
            counts.setdefault(support, item.bound)
            counts.setdefault(frozenset(-lit for lit in support), n - item.bound)
        elif n > 1:
            weighted.append((index, item))
    if not counts:
        return replacements
    for index, item in weighted:
        n = len(item.lits)
        work -= n + 1
        if work < 0:
            break
        support = frozenset(item.lits)
        k = counts.get(support)
        if k is None or len(support) != n:
            continue
        weights = item.get_weights()
        if any(w <= 0 for w in weights):
            continue
        work -= n * (n.bit_length() + 2)
        if work < 0:
            break
        ordered = sorted(weights)
        lo, hi = sum(ordered[:k]), sum(ordered[-k:])
        bound = item.bound
        if bound < lo or (item.cmp_op == "==" and bound > hi):
            replacements[index] = Reduction(((),))
        elif (item.cmp_op == "<=" and bound >= hi) or lo == hi:
            replacements[index] = Reduction()
        elif bound == lo:
            cutoff = ordered[k - 1]
            replacements[index] = Reduction(tuple(
                (lit if weight < cutoff else -lit,)
                for lit, weight in zip(item.lits, weights) if weight != cutoff
            ))
        elif item.cmp_op == "==" and bound == hi:
            cutoff = ordered[-k]
            replacements[index] = Reduction(tuple(
                (lit if weight > cutoff else -lit,)
                for lit, weight in zip(item.lits, weights) if weight != cutoff
            ))
        else:
            # sum(lit) == k, so subtracting m*k from both sides is exact.
            # All remaining weights stay positive; at least one term vanishes.
            # The <= bound and its complemented >= bound both decrease.
            m = ordered[0]
            terms = [(lit, w - m) for lit, w in zip(item.lits, weights) if w > m]
            lits, residual_weights = zip(*terms)
            replacements[index] = Reduction(residual=(lits, residual_weights, bound - m * k))
    return replacements

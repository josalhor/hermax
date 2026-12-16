"""Bounded exact conservation deductions for guarded affine definitions.

The caller supplies permanent hard rows and trusted singleton guarded rows.
No inference from names, SAT clauses, objectives, or solve assumptions.
"""

from collections import defaultdict

from .engine import Row
from .affine_batch import prepare_batch


def gated_conservation(entries, integer_ids, boolean_ids, *, work=30000, cap=64):
    """Infer sum(a_i * y_i) = k*g from sum(a_i*x_i) = k and
    g -> y_i=x_i, not g -> y_i=0 (also for complemented g).

    Every output is a consequence of the premises in both Boolean cases.
    Return only complete rows; a budget exit never produces a partial sum.
    """
    batch, used = prepare_batch(entries, integer_ids, boolean_ids, work)
    if batch is None:
        return (), used
    equalities = []
    known = set()

    def charge(n):
        nonlocal used
        if used + n > work:
            return False
        used += n
        return True

    for r in batch.hard:
        if not charge(1 + len(r.a)):
            return (), used
        if r.eq and 2 <= len(r.a) <= 32 and all(
            i in integer_ids and 0 < abs(a) <= 16 for i, a in r.a
        ) and abs(r.lo) <= 4096:
            equalities.append(r)
    mappings = defaultdict(dict)
    for source, target, guard in batch.copies:
        if not charge(1):
            return (), used
        mappings[source].setdefault(guard, target)

    result = []
    for r in equalities:
        if len(result) >= cap:
            break
        # The smallest index is the cheapest candidate set to intersect.
        source = min((i for i, _ in r.a), key=lambda i: len(mappings.get(i, ())))
        for guard in sorted(mappings.get(source, ())):
            if not charge(len(r.a) + 1):
                return tuple(result), used
            if not all(guard in mappings.get(i, ()) for i, _ in r.a):
                continue
            targets = [(mappings[i][guard], a) for i, a in r.a]
            # Do not generate a tautological or self-referential copy of the
            # original row; repeated target IDs are fine (Row.make merges them).
            g, active = guard
            if g in integer_ids:
                continue
            bound = 0 if active else r.lo
            candidate = Row.make(
                targets + [(g, -r.lo if active else r.lo)], bound, bound
            )
            if candidate not in batch.hard_set and candidate not in known:
                known.add(candidate)
                result.append(candidate)
                if len(result) >= cap:
                    break
    return tuple(result), used

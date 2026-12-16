"""Retained-witness deletion policy, using exact bounded arithmetic queries."""
from .queries import WitnessBounds, sides


def prune_inequalities(entries, keep, history, domains, *, budget=20000):
    mask = list(keep)
    query = WitnessBounds(domains, budget=budget)
    removed = 0

    def finish():
        return tuple(mask), dict(inequality_removed=removed, inequality_work=query.work)

    for batch, prior in ((history, True), (entries, False)):
        for k, e in enumerate(batch):
            if not query.charge(1):
                return finish()
            if not e.hard or (not prior and (not mask[k] or e.label not in ("", "native_deferred_pb"))):
                continue
            if not query.add(e.row, None if prior else k):
                return finish()

    # Each step preserves the conjunction. Removed rows cannot witness deletion.
    for k in range(len(entries)-1, -1, -1):
        if not query.charge(1):
            break
        e = entries[k]
        if not mask[k] or not e.hard or e.order or e.label or len(e.row.a) < 2:
            continue
        if (e.row.lo is None) == (e.row.hi is None):
            continue
        for a, b in sides(e.row):
            if query.implies_lower(a, b, admissible=lambda j: j is None or (j != k and mask[j])):
                mask[k] = False
                removed += 1
    return finish()

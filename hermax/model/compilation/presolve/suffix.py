"""Conservative, exact-cost simplification of newly emitted clauses.

Input units must be logical consequences of the complete hard model. The output
retains explicit units for every substituted variable. No SAT solver, no new IDs.
The candidate is accepted only if it does not increase clauses/literals/width.
UP dominance follows from equivalence to F plus the explicit units under UP.
"""

from .planner import Cost


def cost(rows):
    n = l = w = 0
    for r in rows:
        n += 1
        l += len(r)
        w = max(w, len(r))
    return Cost(n, l, w)


def simplify_suffix(rows, fixed, *, literal_budget=250_000):
    # The caller should avoid snapshotting an enormous suffix; this pure helper
    # also caps the actual transformation work. Unused units are never added.
    raw = []
    used = set()
    work = 0
    for r in rows:
        r = tuple(r)
        work += len(r) + 1
        if work > literal_budget:
            return None, {"suffix_budget_exit": 1}
        raw.append(r)
        for x in r:
            if abs(x) in fixed:
                used.add(abs(x))
    if not used:
        return None, {"suffix_fixed": 0}
    # Ensure units explicitly, not just inferred via clauses being rewritten.
    units = {i if fixed[i] else -i for i in used}
    out = [(u,) for u in sorted(units, key=abs)]
    for r in raw:
        if any(x in units for x in r):
            continue
        out.append(tuple(x for x in r if -x not in units))
    a, b = cost(raw), cost(out)
    stats = {
        "suffix_fixed": len(used),
        "suffix_before_clauses": a.clauses,
        "suffix_before_literals": a.literals,
        "suffix_candidate_clauses": b.clauses,
        "suffix_candidate_literals": b.literals,
    }
    if b.dominates(a) and b != a:
        stats["suffix_accepted"] = 1
        return tuple(out), stats
    stats["suffix_rejected"] = 1
    return None, stats


def bit_fixed(domain, lb, index):
    """Whether one offset-binary bit is fixed on the exact/outer domain.
    A contiguous interval crosses a toggle iff the shifted endpoints differ.
    """
    if domain.vals is None:
        lo = (domain.lo - lb) >> index
        hi = (domain.hi - lb) >> index
        return (lo & 1) if lo == hi else None
    a = ((domain.vals[0] - lb) >> index) & 1
    return a if all((((x - lb) >> index) & 1) == a for x in domain.vals) else None

"""Share exact complementary affine reifications within one hard batch.

Only equality/disequality pairs are recognized. An implication on its own
is never a witness. Every public indicator remains a distinct SAT literal.
"""

from collections import defaultdict
from math import gcd


def equality_key(terms, rhs):
    """Canonical integer equation; return None for constants or off-lattice rows."""
    merged = defaultdict(int)
    for i, a in terms:
        merged[i] += a
    items = tuple(sorted((i, a) for i, a in merged.items() if a))
    if not 2 <= len(items) <= 4:
        return None
    divisor = gcd(*(a for _, a in items))
    if rhs % divisor:
        return None
    if items[0][1] < 0:
        divisor = -divisor
    return tuple((i, a // divisor) for i, a in items), rhs // divisor


def plan_reification_sharing(descriptors, *, work=50_000):
    """Return (first index, replacement clauses) for duplicate complete pairs.

    Each descriptor is None or (equation key, comparator, signed guard).
    Adjacent complementary rows with opposite guards define an exact indicator.
    Only the first pair for a key is a witness; it is never replaced.
    """
    witnesses = {}
    result = []
    previous = None
    for index, current in enumerate(descriptors):
        work -= 1
        if work < 0:
            break
        if previous is not None and current is not None:
            key, op, guard = previous
            other, reverse, opposite = current
            if key == other and {op, reverse} == {"==", "!="} and guard == -opposite:
                flag = guard if op == "==" else -guard
                witness = witnesses.get(key)
                if witness is None:
                    witnesses[key] = flag
                elif witness == flag:
                    result.append((index - 1, ()))
                elif witness == -flag:
                    result.append((index - 1, ((),)))
                else:
                    result.append((index - 1, ((-witness, flag), (witness, -flag))))
                previous = None
                continue
        previous = current
    return tuple(result)

"""Exact (auxiliary variables, clauses) sizes for independent Boolean inputs."""

from functools import lru_cache

import hermax_pycard

from hermax.internal import _encoding_policy as limits
from hermax.internal import _pbamo


@lru_cache(maxsize=4096)
def modulo_size(count: int, bound: int) -> tuple[int, int]:
    if bound >= count:
        return 0, 0
    if bound == count - 1:
        return 0, 1
    if bound == 0:
        return 0, count
    _, (variables, *widths) = hermax_pycard._kmtotalizer_optimum(count, bound)
    return variables, sum(widths)


def sequential_size(count: int, bound: int) -> tuple[int, int]:
    if bound >= count:
        return 0, 0
    if bound == count - 1:
        return 0, 1
    return bound * (count - bound), (2 * bound + 1) * (count - bound) - bound


@lru_cache(maxsize=4096)
def shared_equality_size(count: int, bound: int) -> tuple[int, int]:
    return _pbamo._unit_equality_size(count, min(bound, count - bound))


def _dominates(candidate, current):
    variables, clauses = candidate
    return variables <= current[0] and clauses <= current[1] and candidate != current


def prefer_sequential(count: int, bound: int) -> bool:
    return 1 < bound < count - 1 and _dominates(
        sequential_size(count, bound),
        modulo_size(count, bound),
    )


def _modulo_equality_size(count, bound):
    upper = modulo_size(count, bound)
    lower = modulo_size(count, count - bound)
    return upper[0] + lower[0], upper[1] + lower[1]


def prefer_shared_equality(count: int, bound: int) -> bool:
    if min(bound, count - bound) < 2:
        return False
    candidate = shared_equality_size(count, bound)
    compact = _modulo_equality_size(count, bound)
    if _dominates(candidate, compact):
        return True
    # Preserve the established eligibility envelope for a propagation-
    # motivated trade-off. The optimal tree's exact size is used for
    # actual estimates and for dominance; it does not by itself expand
    # the set of non-dominating hard encodings we select.
    variables, clauses = candidate
    product = bound * (count - bound)
    return not limits.exceeds_limits(
        states=max(variables, product - 1),
        clauses=max(0, clauses - compact[1], 5 * product - count - 1 - compact[1]),
    )


def paired_atmost_two_size(count: int) -> tuple[int, int] | None:
    if not 6 <= count <= 128:
        return None
    singles = 1 if count % 2 else 2
    pairs = (count - singles) // 2
    return 3 * pairs - 3, 9 * pairs - 9 + (1 if singles == 1 else 4)


def reified_equality_lower_bound(count: int, bound: int) -> tuple[int, int]:
    """Lower bound for equality reification with 2 <= bound <= count - 2."""
    equality = (
        shared_equality_size(count, bound)
        if prefer_shared_equality(count, bound)
        else _modulo_equality_size(count, bound)
    )
    sizes = [equality]
    for limit in (bound - 1, count - bound - 1):
        if limit == 1:
            # Conservative AMO bound, independent of the native policy cutoff.
            sizes.append((0, count - 1))
        elif limit == 2 and (paired := paired_atmost_two_size(count)) is not None:
            sizes.append(paired)
        else:
            sizes.append(
                sequential_size(count, limit)
                if prefer_sequential(count, limit)
                else modulo_size(count, limit)
            )
    return 1 + sum(size[0] for size in sizes), sum(size[1] for size in sizes)

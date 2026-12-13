
"""Essential monotone boundary cuts, independent of SAT representations."""
from collections.abc import Callable, Iterator


def affine_leq_cuts(width_x, step_x, width_y, step_y, bound):
    """Yield essential x >= k -> y <= limit cuts for nonnegative counts."""
    k = max(0, (bound - step_y * width_y) // step_x + 1)
    while k <= width_x:
        limit = (bound - step_x * k) // step_y
        yield k, limit
        if limit < 0:
            break
        k = (bound - step_y * limit) // step_x + 1


def last_leq(value: Callable[[int], int], width: int, bound: int) -> int:
    """Last rank whose monotone value is <= bound, or -1."""
    lo, hi = 0, width + 1
    while lo < hi:
        mid = (lo + hi) // 2
        if value(mid) <= bound:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


def monotone_leq_cuts(width_x: int, value_x: Callable[[int], int],
                      width_y: int, value_y: Callable[[int], int],
                      bound: int) -> Iterator[tuple[int, int]]:
    """Same frontier as affine_leq_cuts, for arbitrary monotone rank values.

    Invert each function to skip plateaus and repeated consequent bounds.
    Cost depends on emitted cuts, not the number of ranks in either domain.
    """
    k = last_leq(value_x, width_x, bound - value_y(width_y)) + 1
    while k <= width_x:
        limit = last_leq(value_y, width_y, bound - value_x(k))
        yield k, limit
        if limit < 0:
            break
        k = last_leq(value_x, width_x, bound - value_y(limit)) + 1

def complement_leq_cuts(width_x, width_y, cuts):
    """Essential cuts for the complementary relation in reversed ranks.

    A row whose last admissible y is L has last admissible reversed
    y equal to width_y-L-1 in the complement. Reverse the breakpoints
    instead of evaluating or inverting the original functions again.
    """
    if not cuts:
        yield 0, -1
        return
    last = cuts[-1][1]
    if last >= 0:
        yield 0, width_y-last-1
    for j in range(len(cuts)-1, -1, -1):
        rank, _ = cuts[j]
        if rank == 0:
            break
        previous = cuts[j-1][1] if j else width_y
        yield width_x-rank+1, width_y-previous-1

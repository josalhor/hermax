"""Simultaneous reservoir events."""

from bisect import bisect_right
from collections import defaultdict
from itertools import accumulate
from numbers import Integral

from ..compilation.circuit import ExactCircuit
from ..expressions import Literal, PBExpr, sum_expr
from .common import _boolean_inputs, _group, _integer_items, _physical_value, _defer_global
from .ordering import _order_indicator
from ..compilation.presolve.native_metadata import GlobalFacts


def _jump_bounds(model, events):
    """Bound a simultaneous jump, accounting for opposite flag polarities."""
    constant = 0
    weights = defaultdict(int)
    for _, demand, flag in events:
        if flag is True:
            constant += demand
        else:
            lit = model._lit_to_dimacs(flag)
            if lit < 0:
                constant += demand
                demand = -demand
            weights[abs(lit)] += demand
    return (
        constant + sum(min(0, w) for w in weights.values()),
        constant + sum(max(0, w) for w in weights.values()),
    )


def _profile(groups, sign):
    """Upper bound on sign * level. Positive jumps enter early, negative ones late."""
    changes = defaultdict(int)
    for time, low, high in groups:
        jump = high if sign > 0 else -low
        changes[time.lb] += max(0, jump)
        changes[time.ub] += min(0, jump)

    points = sorted(changes)
    levels = list(accumulate((changes[t] for t in points), initial=0))
    # Range maxima over endpoint indices, independent of the horizon.
    n = len(levels)
    tree = [0] * n + levels
    for i in range(n - 1, 0, -1):
        tree[i] = max(tree[2 * i], tree[2 * i + 1])

    def peak(start, end):
        left = n + bisect_right(points, start)
        if start == end:
            return tree[left]
        right = n + bisect_right(points, end)
        result = tree[left]
        while left <= right:
            if left % 2:
                result = max(result, tree[left])
                left += 1
            if not right % 2:
                result = max(result, tree[right])
                right -= 1
            left //= 2
            right //= 2
        return result

    return peak


def _checks(model, events, minimum, maximum):
    grouped = defaultdict(list)
    for event in events:
        grouped[id(event[0])].append(event)
    groups = [(row[0][0], *_jump_bounds(model, row)) for row in grouped.values()]
    groups.sort(key=lambda group: group[0].lb)
    # Windows that touch can fire simultaneously and must stay together.
    blocks = []
    earliest = end = groups[0][0].lb
    for i, (time, _, _) in enumerate(groups):
        if time.lb > end:
            blocks.append((i, end))
        end = max(end, time.ub)
    latest = end
    blocks.append((len(groups), latest))
    flags = [abs(model._lit_to_dimacs(p)) for _, _, p in events if p is not True]
    shared = len(set(flags)) < len(flags)
    final_low, final_high = _jump_bounds(model, events)
    # Checkpoints are (event index, strict offset) or (None, fixed tick).
    checks = defaultdict(list)
    for sign, limit in ((1, maximum), (-1, -minimum)):
        peak = _profile(groups, sign)
        if peak(earliest, latest) <= limit:
            continue
        jumps = [(t, lo, hi) if sign > 0 else (t, -hi, -lo) for t, lo, hi in groups]
        if latest - earliest + 1 <= len(events):
            # Jumps are already sorted by earliest time. Sweep positive
            # windows once instead of rescanning every group for each tick.
            windows = iter((t.lb, t.ub) for t, _, hi in jumps if hi > 0)
            window = next(windows, None)
            end = earliest - 1
            for tick in range(earliest, latest + 1):
                while window is not None and window[0] <= tick:
                    end = max(end, window[1])
                    window = next(windows, None)
                if tick <= end and peak(tick, tick) > limit:
                    checks[None, tick].append(sign)
            continue

        after, before, local = [], [], []
        start = 0
        for stop, end in blocks:
            forward, reverse = [], []
            for i in range(start, stop):
                t, lo, hi = jumps[i]
                if hi > 0 and peak(t.lb, t.ub) > limit:
                    forward.append((i, 0))
                # Immediately before this time the anchor group is absent.
                if lo < 0 and (
                    peak(t.lb - 1, t.lb - 1) > limit
                    or (t.lb < t.ub and peak(t.lb, t.ub - 1) - max(0, hi) > limit)
                ):
                    reverse.append((i, 1))
            after.extend(forward)
            before.extend(reverse)
            # A violation ends at a correcting jump or persists to the
            # boundary. Boundary checks include the entire preceding history.
            if end < latest:
                if peak(end, end) > limit:
                    reverse.append((None, end))
            elif (final_high if sign > 0 else -final_low) > limit:
                if shared:
                    checks[None, latest].append(sign)
                else:
                    reverse.append((None, latest))
                    before.append((None, latest))
            local.extend(min(forward, reverse, key=len))
            start = stop
        for key in min(after, before, local, key=len):
            checks[key].append(sign)
    return groups, checks


def reservoir(model, times, demands, minimum, maximum, presence):
    times = _integer_items(model, times)
    demands = tuple(demands)
    if any(not isinstance(value, Integral) for value in (*demands, minimum, maximum)):
        raise TypeError("Reservoir demands and bounds must be integer constants.")
    if not minimum <= 0 <= maximum:
        raise ValueError("Reservoir bounds must include the initial level of zero.")
    presence = (True,) * len(times) if presence is None else tuple(presence)
    _boolean_inputs(model, presence)
    if len(times) != len(demands) or len(times) != len(presence):
        raise ValueError("Reservoir requires one demand and presence flag per event.")
    events = [
        (time, int(demand), present)
        for time, demand, present in zip(times, demands, presence)
        if demand and present is not False
    ]
    if not events:
        return _group(model, ())
    events = tuple(
        (t, d, Literal(p._model, p.id, p.name, p.polarity) if isinstance(p, Literal) else p)
        for t, d, p in events
    )

    level = _final_level(model, events)
    return _defer_global(
        model,
        lambda: _lower_reservoir(model, events, minimum, maximum),
        facts=GlobalFacts(rows=(level >= int(minimum), level <= int(maximum))),
    )


def _final_level(model, events):
    return sum_expr((d * p for _, d, p in events), PBExpr(model, []))


def _lower_reservoir(model, events, minimum, maximum):
    events = tuple((_physical_value(t), d, p) for t, d, p in events)

    def bounds(level):
        return level >= int(minimum), level <= int(maximum)

    if all(d > 0 for _, d, _ in events) or all(d < 0 for _, d, _ in events):
        level = _final_level(model, events)
        return _group(model, bounds(level))

    groups, checks = _checks(model, events, int(minimum), int(maximum))
    parts = []
    with ExactCircuit(model, shared=True) as circuit:
        for (index, offset), signs in checks.items():
            terms = []
            for time, demand, present in events:
                if index is None:
                    if time.lb > offset:
                        continue
                    occurs = True if time.ub <= offset else time <= offset
                else:
                    occurs = _order_indicator(model, time, groups[index][0], offset)
                terms.append(demand * circuit.and2(present, occurs))
            level = sum_expr(terms, PBExpr(model, []))
            if 1 in signs:
                parts.append(level <= int(maximum))
            if -1 in signs:
                parts.append(level >= int(minimum))
    return _group(model, parts)

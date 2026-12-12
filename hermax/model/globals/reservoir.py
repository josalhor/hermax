"""Simultaneous reservoir events."""

from numbers import Integral

from .._circuit import ExactCircuit
from ..expressions import PBExpr, sum_expr
from .common import _boolean_inputs, _group, _integer_items
from .cumulative import _order_indicator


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
    events = [(time, int(demand), present)
              for time, demand, present in zip(times, demands, presence) if demand and present is not False]
    if not events:
        return _group(model, ())

    def bounds(level):
        return level >= int(minimum), level <= int(maximum)

    if all(d > 0 for _, d, _ in events) or all(d < 0 for _, d, _ in events):
        level = sum_expr((d * present for _, d, present in events), PBExpr(model, []))
        return _group(model, bounds(level))

    earliest = min(time.lb for time, _, _ in events)
    latest = max(time.ub for time, _, _ in events)
    parts = []
    with ExactCircuit(model, shared=True) as circuit:
        if latest - earliest + 1 <= len(events):
            for t in range(earliest, latest + 1):
                level = sum_expr((d * circuit.and2(present, time <= t)
                                  for time, d, present in events), PBExpr(model, []))
                parts.extend(bounds(level))
        else:
            # A new upper (lower) violation needs a positive (negative)
            # event at that time, even when several events coincide.
            # Shared presence literals can cancel or reinforce one another.
            # The final level exposes those dependencies without time tests.
            flags = [abs(model._lit_to_dimacs(p)) for _, _, p in events if p is not True]
            if len(set(flags)) < len(flags):
                total = sum_expr((d * p for _, d, p in events), PBExpr(model, []))
                parts.extend(bounds(total))
            checkpoints = {}
            for time, demand, _ in events:
                checkpoints.setdefault(id(time), (time, set()))[1].add(demand > 0)
            for checkpoint, signs in checkpoints.values():
                level = sum_expr((d * circuit.and2(present, _order_indicator(model, time, checkpoint))
                                  for time, d, present in events), PBExpr(model, []))
                if True in signs:
                    parts.append(level <= int(maximum))
                if False in signs:
                    parts.append(level >= int(minimum))
    return _group(model, parts)

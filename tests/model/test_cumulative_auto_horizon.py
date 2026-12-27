"""The automatic backend checks ticks for binary starts on short horizons."""

import random

import pytest

from hermax.model import Model


def _size(horizon, demands, capacity, backend):
    model = Model()
    starts = [model.int(f"s{i}", 0, horizon - 3) for i in range(len(demands))]
    model &= model.cumulative(starts, [2] * len(demands), demands, capacity, backend=backend)
    return len(model.to_cnf().clauses)


def test_auto_matches_ticks_on_short_horizons_and_events_on_long_ones():
    demands = [1, 2, 3] * 4
    assert _size(90, demands, 5, "auto") == _size(90, demands, 5, "time")
    assert _size(90, demands, 5, "auto") < _size(90, demands, 5, "task")
    assert _size(400, demands, 5, "auto") == _size(400, demands, 5, "task")


def test_auto_keeps_pairwise_orders_for_disjunctive_jobs():
    demands = [1] * 12
    assert _size(90, demands, 1, "auto") == _size(90, demands, 1, "task")


@pytest.mark.parametrize("mode", ["post", "iff"])
def test_short_binary_horizon_agrees_with_enumeration(mode):
    rng = random.Random(4)
    outcomes = set()
    for _ in range(4):
        count = 9
        durations = [rng.randint(1, 30) for _ in range(count)]
        demands = [rng.randint(1, 3) for _ in range(count)]
        capacity = rng.randint(5, 9)
        model = Model()
        starts = [model.int(f"s{i}", 0, 66) for i in range(count)]
        constraint = model.cumulative(starts, durations, demands, capacity)
        flag = model.bool("flag")
        model &= constraint.iff(flag) if mode == "iff" else constraint
        model.solve()
        assert all(start.encoding == "binary" for start in starts)
        for _ in range(15):
            # Assumptions keep the declared domains, and so the binary starts.
            values = [rng.randint(0, 66) for _ in range(count)]
            expected = all(
                sum(r for s, d, r in zip(values, durations, demands) if s <= t < s + d) <= capacity
                for t in values
            )
            outcomes.add(expected)
            result = model.solve(assumptions=[s == v for s, v in zip(starts, values)])
            if mode == "iff":
                assert bool(result[flag]) is expected
            else:
                assert (result.status != "unsat") is expected
    assert outcomes == {False, True}

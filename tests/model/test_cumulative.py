import pytest
import random
import itertools
from hermax.model import Model


def _solve_ok(m: Model):
    r = m.solve()
    assert r.ok, f"expected satisfiable/optimal model, got status={r.status}"
    return r


def test_explicit_cumulative_time_uses_ticks_with_binary_starts():
    m = Model()
    m.set_integer_binary_threshold(4)
    x, y = m.int("x", 0, 3), m.int("y", 1, 4)
    assert x._binary_primary and y._binary_primary
    condition = m.cumulative([x, y], [2, 2], [1, 1], 1, backend="time")
    assert x._encoding_pending and y._encoding_pending
    m.compile()
    assert list(condition._posting_factory()._encoding._events()) == list(range(5))

    guard = m.bool("guard")
    m &= condition.only_if(guard)
    m &= x == 1
    m &= y == 1
    assert m.solve(assumptions=[guard]).status == "unsat"
    assert m.solve(assumptions=[~guard]).ok


@pytest.mark.parametrize("backend", ["auto", "time", "task"])
def test_cumulative_rejects_overload_and_allows_feasible_schedule(backend):
    m_unsat = Model()
    s1u = m_unsat.int("s1", 0, 5)
    s2u = m_unsat.int("s2", 0, 5)
    m_unsat &= s1u == 0
    m_unsat &= s2u == 0
    m_unsat &= m_unsat.cumulative([s1u, s2u], [2, 2], [2, 2], 3, backend=backend)
    assert m_unsat.solve().status == "unsat"

    m_sat = Model()
    s1 = m_sat.int("s1", 0, 5)
    s2 = m_sat.int("s2", 0, 5)
    m_sat &= s1 == 0
    m_sat &= s2 == 2
    m_sat &= m_sat.cumulative([s1, s2], [2, 2], [2, 2], 3, backend=backend)
    r = _solve_ok(m_sat)
    assert r[s1] == 0
    assert r[s2] == 2


def test_cumulative_random_fixed_schedules_match_direct_capacity_check():
    rng = random.Random(3)

    for backend in ["auto", "time", "task"]:
        for case in range(18):
            starts = [rng.randint(0, 4) for _ in range(3)]
            durations = [rng.randint(1, 3) for _ in range(3)]
            demands = [rng.randint(1, 3) for _ in range(3)]
            capacity = rng.randint(1, 5)

            overload = False
            horizon = max(s + d for s, d in zip(starts, durations))
            for t in range(horizon):
                load = sum(
                    demand
                    for start, duration, demand in zip(starts, durations, demands)
                    if start <= t < start + duration
                )
                if load > capacity:
                    overload = True
                    break

            m = Model()
            vars_ = [m.int(f"s_{backend}_{case}_{i}", 0, 6) for i in range(3)]
            for v, start in zip(vars_, starts):
                m &= v == start
            m &= m.cumulative(vars_, durations, demands, capacity, backend=backend)
            status = m.solve().status
            assert status == ("unsat" if overload else "sat")


def test_cumulative_task_backend_exhaustive_small_overlap_cases_match_direct_check():
    durations = [2, 2, 2]
    demands = [1, 1, 1]
    capacity = 1

    for starts in itertools.product(range(3), repeat=3):
        overload = False
        horizon = max(s + d for s, d in zip(starts, durations))
        for t in range(horizon):
            load = sum(
                demand
                for start, duration, demand in zip(starts, durations, demands)
                if start <= t < start + duration
            )
            if load > capacity:
                overload = True
                break

        m = Model()
        vars_ = [m.int(f"s_task_exh_{i}", 0, 2) for i in range(3)]
        for v, start in zip(vars_, starts):
            m &= v == start
        m &= m.cumulative(vars_, durations, demands, capacity, backend="task")
        status = m.solve().status
        assert status == ("unsat" if overload else "sat")


def test_cumulative_auto_prefers_time_for_dense_start_windows():
    m = Model()
    starts = m.int_vector("s", 3, 0, 49)
    constraint = m.cumulative(starts, [2] * 3, [1] * 3, 2)
    assert all(x._encoding_pending for x in starts)
    m.compile()
    assert constraint._posting_factory()._encoding.backend == "time"


def test_cumulative_auto_prefers_task_for_sparse_start_windows():
    m = Model()
    starts = [m.int("first", 0, 1), m.int("second", 100, 101)]
    constraint = m.cumulative(starts, [101, 2], [1, 1], 1)
    assert all(x._encoding_pending for x in starts)
    m.compile()
    assert constraint._posting_factory()._encoding.backend == "task"


@pytest.mark.parametrize("backend", ["auto", "time", "task"])
def test_disjoint_activity_envelopes_make_cumulative_tautological(backend):
    m = Model()
    starts = [m.int("early", 0, 2), m.int("late", 4, 7)]
    constraint = m.cumulative(starts, [2, 3], [2, 2], 2, backend=backend)
    before = m.to_cnf()
    m &= constraint
    after = m.to_cnf()
    assert (after.nv, after.clauses) == (before.nv, before.clauses)

    flag = m.bool("flag")
    m &= constraint.iff(flag)
    assert m.solve(assumptions=[flag]).status == "sat"
    assert m.solve(assumptions=[~flag]).status == "unsat"


def test_fixed_cumulative_time_horizon_ends_at_last_possible_start():
    m = Model()
    x = m.int("x", 0, 10)
    constraint = m.cumulative([x], [1_000_000], [2], 1, backend="time")
    m.compile()
    assert list(constraint._posting_factory()._encoding._events()) == list(range(11))
    m &= constraint
    assert m.solve().status == "unsat"

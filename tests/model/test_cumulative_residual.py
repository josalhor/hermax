"""Independent subset and projected schedule checks for fixed Cumulative."""

from itertools import combinations, product
from random import Random
from types import SimpleNamespace

import pytest
from pysat.solvers import Solver

from hermax.model import Model
from hermax.model.globals.cumulative import _overlapping_job_pairs, _residual_plan


def test_residual_plan_matches_subset_oracle():
    rng = Random(621)
    for _ in range(250):
        m = Model()
        capacity = rng.randint(1, 9)
        jobs = []
        for i in range(rng.randint(2, 7)):
            lo = rng.randint(-4, 4)
            jobs.append(
                (
                    m.int(str(i), lo, lo + rng.randrange(4)),
                    rng.randint(1, 5),
                    rng.randint(1, capacity),
                )
            )
        indices = range(len(jobs))
        pairs = set()
        needed = set()
        for t in range(-4, 8):
            active = [i for i, (s, d, _) in enumerate(jobs) if s.lb <= t < s.ub + d]
            pairs.update(
                (i, j) for i, j in combinations(active, 2) if jobs[i][2] + jobs[j][2] > capacity
            )
            for size in range(3, len(active) + 1):
                for group in combinations(active, size):
                    if sum(jobs[i][2] for i in group) > capacity and all(
                        pair not in pairs for pair in combinations(group, 2)
                    ):
                        needed.update(i for i in group if t <= jobs[i][0].ub)
        plan = _residual_plan(jobs, capacity)
        if not pairs:
            assert plan is None
            continue
        conflicts, checks = plan
        assert set(conflicts) == pairs
        assert {i for i, _ in checks} == needed
        for i, candidates in checks:
            s, _, w = jobs[i]
            assert set(candidates) == {
                j
                for j, (other, d, r) in enumerate(jobs)
                if i != j and r + w <= capacity and other.lb <= s.ub and other.ub + d > s.lb
            }


def _valid(starts, durations, demands, capacity):
    return all(
        sum(w for s, d, w in zip(starts, durations, demands) if s <= t < s + d) <= capacity
        for t in starts
    )


@pytest.mark.parametrize("threshold", [2, None])
@pytest.mark.parametrize("mode", ["hard", "negative", "guard", "iff", "nested"])
@pytest.mark.parametrize(
    "indices,durations,demands,capacity",
    [
        ([0, 1, 2, 3], [2, 1, 2, 2], [4, 2, 2, 2], 5),  # pairs and a triple
        ([0, 1, 2], [1, 2, 3], [4, 2, 1], 5),  # only one incompatible pair
        ([0, 1, 1, 2], [1, 2, 1, 2], [4, 2, 2, 2], 5),
        ([0, 0, 1], [1, 1, 0], [3, 3, 7], 5),
        ([0, 1, 2], [0, 1, 2], [8, 0, 7], 5),
        ([0, 1, 2], [1, 1, 1], [2, 2, 2], 2),
        ([0], [1], [1], 0),
        ([], [], [], 0),
    ],
)
def test_residual_projection(threshold, mode, indices, durations, demands, capacity):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    xs = [m.int(f"x{i}", -1, 1 + (i % 2)) for i in sorted(set(indices))]
    g, out = m.bool(), m.bool()
    c = m.cumulative([xs[i] for i in indices], durations, demands, capacity)
    relation = {
        "hard": lambda: c,
        "negative": lambda: ~c,
        "guard": lambda: c.only_if(g),
        "iff": lambda: c.iff(out),
        "nested": lambda: c.only_if(g).iff(out),
    }[mode]()
    m &= relation
    m &= relation
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in product(*(range(x.lb, x.ub + 1) for x in xs)):
            actual = _valid([values[i] for i in indices], durations, demands, capacity)
            fixed = [
                m._lit_to_dimacs(lit) for x, v in zip(xs, values) for lit in x._exact_value_atoms(v)
            ]
            for enabled, bit in product((False, True), repeat=2):
                valid = {
                    "hard": actual,
                    "negative": not actual,
                    "guard": not enabled or actual,
                    "iff": bit == actual,
                    "nested": bit == (not enabled or actual),
                }[mode]
                assumptions = fixed + [g.id if enabled else -g.id, out.id if bit else -out.id]
                assert solver.solve(assumptions=assumptions) == valid, (values, enabled, bit)


def test_residual_unposted_then_incremental_soft_with_ends():
    m = Model()
    m.set_integer_binary_threshold(2)
    xs = m.int_vector("s", 4, 0, 3)
    end = m.int("end", 1, 4)
    c = m.cumulative(xs, [1] * 4, [4, 2, 2, 2], 5, ends=[end, 2, 2, 3])
    assert m.solve(assumptions=[x == 0 for x in xs] + [end == 3]).ok
    flag = m.bool()
    m &= c.iff(flag)
    m.obj.add(~flag, weight=7)
    assert m.solve().cost == 0
    m &= xs[0] == 0
    assert m.solve(assumptions=[end == 2]).cost == 7
    m &= xs[3] == 1
    assert m.solve().cost == 7
    m &= c
    assert not m.solve().ok


def test_residual_plan_wide_horizon():
    m = Model()
    xs = m.int_vector("s", 4, -(10**9), 10**9)
    jobs = list(zip(xs, [1] * 4, [4, 2, 2, 2]))
    pairs, checks = _residual_plan(jobs, 5)
    assert pairs == [(0, 1), (0, 2), (0, 3)]
    assert checks == [(1, [2, 3]), (2, [1, 3]), (3, [1, 2])]


def test_sparse_overlap_pairs_match_original_windows():
    rng = Random(7833)
    for _ in range(250):
        jobs = []
        for i in range(rng.randrange(1, 50)):
            lo = rng.randrange(-30, 31)
            jobs.append((SimpleNamespace(lb=lo, ub=lo + rng.randrange(6)), rng.randrange(1, 6), 1))
        if rng.randrange(2):
            jobs.extend(jobs[:3])
        rng.shuffle(jobs)
        expected = [
            (i, j)
            for i, j in combinations(range(len(jobs)), 2)
            if jobs[i][0].lb < jobs[j][0].ub + jobs[j][1]
            and jobs[j][0].lb < jobs[i][0].ub + jobs[i][1]
        ]
        assert sorted(_overlapping_job_pairs(jobs)) == expected


def test_sparse_residual_planner_keeps_original_pair_and_candidate_order():
    jobs = [
        (SimpleNamespace(lb=10 * (i // 4), ub=10 * (i // 4) + 2), 2, (4, 2, 2, 2)[i % 4])
        for i in range(1000)
    ]
    Random(482).shuffle(jobs)
    pairs, checks = _residual_plan(jobs, 5)
    expected_pairs = []
    expected_checks = []
    for i, (start, _, weight) in enumerate(jobs):
        neighbors = [j for j, (other, _, _) in enumerate(jobs) if j != i and start.lb == other.lb]
        expected_pairs.extend((i, j) for j in neighbors if i < j and weight + jobs[j][2] > 5)
        if weight == 2:
            expected_checks.append((i, [j for j in neighbors if jobs[j][2] == 2]))
    assert pairs == expected_pairs
    assert checks == expected_checks

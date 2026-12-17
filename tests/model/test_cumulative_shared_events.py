import itertools
import pytest
from pysat.solvers import Solver
from hermax.model import Model
from hermax.model.globals.cumulative import _CumulativeEncoding


def test_task_events_are_distinct_and_skip_large_gaps():
    m = Model()
    starts = [
        m.int(f"s{i}", lo, hi) for i, (lo, hi) in enumerate([(-3, 0), (-1, 2), (1000000, 1000001)])
    ]
    encoding = _CumulativeEncoding(m, tuple((s, 2, 1) for s in starts), 2, "task")
    assert list(encoding._events()) == list(range(-3, 3)) + [1000000, 1000001]


def test_shared_windows_do_not_repeat_capacity_encodings():
    m = Model()
    starts = [m.int(f"s{i}", i % 2 * 10000, i % 2 * 10000 + 10) for i in range(32)]
    before = len(m.to_cnf().clauses)
    m &= m.cumulative(starts, [3] * 32, [1] * 32, 8)
    assert len(m.to_cnf().clauses) - before < 5000
    assert m.solve().ok


@pytest.mark.parametrize("mode", ["post", "iff", "gated_iff"])
@pytest.mark.parametrize(
    "durations,demands,capacity", [([2, 3, 2], [1, 2, 1], 2), ([1, 2, 3], [2, 1, 2], 3)]
)
def test_shared_events_match_time_loads(mode, durations, demands, capacity):
    m = Model()
    lower = [-1, 0, 10]
    starts = [m.int(f"s{i}", lo, lo + 2) for i, lo in enumerate(lower)]
    gate, indicator = m.bool("g"), m.bool("r")
    condition = m.cumulative(starts, durations, demands, capacity, backend="task")
    if mode == "gated_iff":
        condition = condition.only_if(gate)
    m &= condition if mode == "post" else condition.iff(indicator)
    # Compilation may compact a start domain. Thresholds outside that
    # domain become lazy constant literals: define them before the CNF snapshot.
    m.compile()
    thresholds = [[m._lit_to_dimacs(s >= k) for k in range(s.lb + 1, s.ub + 1)] for s in starts]
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        for values, gv, rv in itertools.product(
            itertools.product(range(3), repeat=3), (False, True), (False, True)
        ):
            actual = [v + lo for v, lo in zip(values, lower)]
            valid = all(
                sum(
                    d for s, duration, d in zip(actual, durations, demands) if s <= t < s + duration
                )
                <= capacity
                for t in range(-1, 16)
            )
            expected = (
                valid
                if mode == "post"
                else rv == ((not gv or valid) if mode == "gated_iff" else valid)
            )
            assumptions = []
            for s, value, lits in zip(starts, actual, thresholds):
                assumptions.extend(
                    lit if value >= k else -lit for k, lit in enumerate(lits, s.lb + 1)
                )
            assumptions.extend([gate.id if gv else -gate.id, indicator.id if rv else -indicator.id])
            assert solver.solve(assumptions=assumptions) == expected


def test_shared_overload_events_propagate_reified_result():
    m = Model()
    starts = [m.int(f"s{i}", 0, 2) for i in range(2)]
    indicator = m.bool("r")
    m &= m.cumulative(starts, [2, 2], [1, 1], 1, backend="task").iff(indicator)
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        assumptions = [m._lit_to_dimacs(s <= 0) for s in starts]
        ok, forced = solver.propagate(assumptions=assumptions)
        assert ok
        assert -indicator.id in forced


@pytest.mark.parametrize("threshold", [None, 2])
def test_variable_duration_pairwise_definitions_shared_across_resources(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    starts = list(m.int_vector("start", 2, 0, 3))
    durations = list(m.int_vector("duration", 2, 0, 2))
    a, b, c, d = [m.bool(k) for k in ("a", "b", "c", "d")]
    first = m.no_overlap(starts, durations, presence=[a, b], backend="pairwise")
    m &= first
    m.compile()
    keys = {
        k for k in m._definitions.canonical if isinstance(k, tuple) and k[0] == "task_end_order"
    }
    assert len(keys) == 2
    flag = m.bool("r")
    second = m.no_overlap(starts, durations, presence=[c, d], backend="pairwise")
    m &= second.iff(flag)
    m.compile()
    assert {
        k for k in m._definitions.canonical if isinstance(k, tuple) and k[0] == "task_end_order"
    } == keys
    variables = starts + durations
    atoms = [
        {v: [m._lit_to_dimacs(p) for p in x._exact_value_atoms(v)] for v in range(x.lb, x.ub + 1)}
        for x in variables
    ]
    flags = [a, b, c, d, flag]
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for s, t, w, z in itertools.product(range(4), range(4), range(3), range(3)):
            valid = not w or not z or s + w <= t or t + z <= s
            for av, bv, cv, dv, rv in itertools.product((False, True), repeat=5):
                expected = (not (av and bv) or valid) and rv == (not (cv and dv) or valid)
                assumptions = [p for lookup, v in zip(atoms, (s, t, w, z)) for p in lookup[v]]
                assumptions.extend(
                    f.id if v else -f.id for f, v in zip(flags, (av, bv, cv, dv, rv))
                )
                assert solver.solve(assumptions=assumptions) == expected

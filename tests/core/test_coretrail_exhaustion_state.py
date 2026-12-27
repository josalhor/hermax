"""Fresh feasibility and exhaustion must preserve incremental query semantics."""

import itertools

import pytest

from hermax.formula import WCNF
from hermax.core.ipamir_solver_interface import SolveStatus


def make_solver(f, **opts):
    native = pytest.importorskip("hermax.core.coretrail_native")
    config = dict(
        solver="g4",
        adapt=False,
        exhaust=True,
        minz=False,
        blo="div",
        trim=0,
        full_stratified=True,
        nohard=True,
    )
    config.update(opts)
    return native.CoreTrail(f, **config)


@pytest.mark.parametrize("adapt,full", itertools.product((False, True), repeat=2))
def test_exhaustion_discovers_hard_unsat(adapt, full):
    f = WCNF()
    for cl in [[-1, -2], [3, 4], [-3, 4], [3, -4], [-3, -4]]:
        f.append(cl)
    for v in (1, 2):
        f.append([v], weight=1)
    s = make_solver(f, adapt=adapt, full_stratified=full)
    try:
        assert not s.solve()
        assert s.get_status() == int(SolveStatus.UNSAT)
        for v, w, ass in [(1, 2, []), (2, 0, [1]), (1, 0, []), (2, 3, [-2])]:
            s.set_soft(v, w)
            assert not s.solve(assumptions=ass)
            assert s.get_status() == int(SolveStatus.UNSAT)
    finally:
        s.close()


@pytest.mark.parametrize("full,minz,adapt", itertools.product((False, True), repeat=3))
def test_exhaustion_rollback_and_assumptions(full, minz, adapt):
    n = 5
    f = WCNF()
    hard = [[-a, -b] for a, b in itertools.combinations(range(1, n + 1), 2)]
    for cl in hard:
        f.append(cl)
    weights = {i: 2 for i in range(1, n + 1)}
    for v, w in weights.items():
        f.append([v], weight=w)
    s = make_solver(f, full_stratified=full, minz=minz, adapt=adapt)
    try:
        for v, w, ass in [
            (None, None, []),
            (1, 7, []),
            (2, 0, [3]),
            (3, 1, [1, 2]),
            (4, 8, []),
            (-1, 5, [-4]),
            (1, 0, []),
            (5, 0, [2]),
            (-1, 0, []),
        ]:
            if v is not None:
                weights[v] = w
                s.set_soft(v, w)
            for a in (ass, []):
                costs = []
                for bits in itertools.product((-1, 1), repeat=n):
                    m = {i * b for i, b in enumerate(bits, 1)}
                    if all(l in m for l in a) and all(any(l in m for l in cl) for cl in hard):
                        costs.append(sum(w for l, w in weights.items() if l not in m))
                ok = s.solve(assumptions=a)
                if costs:
                    assert ok and s.get_status() == int(SolveStatus.OPTIMUM)
                    assert s.get_cost() == min(costs)
                    m = set(s.get_model())
                    assert all(l in m for l in a)
                    assert sum(w for l, w in weights.items() if l not in m) == min(costs)
                else:
                    assert not ok and s.get_status() == int(SolveStatus.UNSAT)
    finally:
        s.close()


@pytest.mark.parametrize("weights", [(1, 1), (1, 7)])
def test_batched_unit_cores_and_cliques_with_replaced_objective(weights):
    # Many disjoint conflicting pairs and many literals that fail by
    # propagation: their list updates are shared, their rollback is not.
    n = 600
    f = WCNF()
    pairs = [(i, i + 1) for i in range(1, n, 2)]
    units = range(n + 1, 2 * n + 1)
    for a, b in pairs:
        f.append([-a, -b])
    for v in units:
        f.append([-v, v + n])
        f.append([-v, -v - n])
    low, high = weights
    for a, b in pairs:
        f.append([a], weight=low)
        f.append([b], weight=high)
    for v in units:
        f.append([v], weight=high)
    s = make_solver(f, adapt=True)
    try:
        assert s.solve()
        assert s.get_cost() == len(pairs) * low + n * high
        # Only one clique and one unit core change.
        s.set_soft(1, high + 1)
        s.set_soft(n + 1, 0)
        assert s.solve()
        assert s.get_cost() == len(pairs) * low + n * high + (high - low) - high
        # Replace the objective: prefer everything false.
        for v in range(1, 2 * n + 1):
            s.set_soft(v, 0)
            s.set_soft(-v, 1)
        assert s.solve()
        assert s.get_cost() == 0
        assert s.solve(assumptions=[1])
        assert s.get_cost() == 1
    finally:
        s.close()


def test_batched_contradictions_and_forced_softs_roll_back():
    n = 300
    f = WCNF()
    selectors = range(2 * n + 1, 3 * n + 1)
    for v in range(1, n + 1):  # softs on both signs
        f.append([v], weight=1 + v % 3)
        f.append([-v], weight=2)
    for v in range(n + 1, 2 * n + 1):  # forced to false by its own assumption
        f.append([v], weight=3)
        f.append([-(v + n), -v])
    both = sum(min(1 + v % 3, 2) for v in range(1, n + 1))
    s = make_solver(f, adapt=True)
    try:
        assert s.solve()
        assert s.get_cost() == both
        # Forced through propagation, then directly, then not at all.
        assert s.solve(assumptions=list(selectors))
        assert s.get_cost() == both + 3 * n
        assert s.solve(assumptions=[-v for v in range(n + 1, 2 * n + 1)])
        assert s.get_cost() == both + 3 * n
        assert s.solve(assumptions=[1, selectors[0]])
        assert s.get_cost() == both + 3
        model = s.get_model()
        assert [abs(lit) for lit in model] == list(range(1, 3 * n + 1))
        assert all(s.val(lit) == 1 and s.val(-lit) == -1 for lit in model)
        assert s.solve()
        assert s.get_cost() == both
    finally:
        s.close()


def test_literal_lookup_matches_model_with_unmapped_variables(tmp_path):
    solver = make_solver(WCNF())
    try:
        solver.reserve_vars(12)
        solver.add_clause([-1])
        solver.add_clause([9])
        solver.set_soft(4, 3)
        expected = [-1, -2, -3, 4, -5, -6, -7, -8, 9, -10, -11, -12]
        for step in range(3):
            if step == 2:
                path = str(tmp_path / "state")
                solver.save(path)
                solver.close()
                solver = type(solver).load(path)
                assert solver.get_model() == expected
            assert solver.solve()
            model = solver.get_model()
            assert model == expected
            assert solver.get_cost() == 0
            assert all(solver.val(lit) == 1 and solver.val(-lit) == -1 for lit in model)
            assert solver.val(13) == solver.val(-13) == 0
    finally:
        solver.close()

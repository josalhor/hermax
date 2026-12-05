"""Model compilation must not capture assumption IDs or replay into stale state."""

import pytest

from hermax.core.coretrail_py.coretrail_solver import CoreTrailSolver
from hermax.non_incremental import RC2
from hermax.model import Model


@pytest.mark.parametrize("backend", [CoreTrailSolver, RC2])
@pytest.mark.parametrize("tiered", [False, True])
def test_one_shot_instance_cannot_silently_keep_old_objective(backend, tiered):
    m = Model()
    x = m.bool("x")
    if tiered:
        m.tier_obj.set_lexicographic(5 * x)
    else:
        m.obj = 5 * x
    kwargs = {"lex_strategy": "stratified"} if tiered else {"incremental": False}
    solver = backend()
    try:
        assert not m.solve(solver=solver, **kwargs)[x]
        if tiered:
            m.tier_obj.set_lexicographic(~x)
        else:
            m.obj = ~x
        with pytest.raises(ValueError, match="fresh instance"):
            m.solve(solver=solver, **kwargs)
        r = m.solve(solver=backend, **kwargs)
        assert r.ok and r[x] and r.cost == 0
    finally:
        solver.close()


@pytest.mark.parametrize("backend", [CoreTrailSolver, RC2])
def test_live_instance_reuse_does_not_replay(backend):
    m = Model()
    x = m.bool("x")
    m.obj = 5 * x
    solver = backend()
    try:
        assert not m.solve(solver=solver)[x]
        m.obj = ~x
        r = m.solve(solver=solver)
        assert r.ok and r[x] and r.cost == 0
        m.close_incremental()
        with pytest.raises(ValueError, match="fresh instance"):
            m.solve(solver=solver)
    finally:
        m.close_incremental()
        solver.close()


@pytest.mark.parametrize("backend", [CoreTrailSolver, RC2])
@pytest.mark.parametrize("incremental", [False, True])
def test_raw_assumption_reserved_before_soft_relaxation(backend, incremental):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= ~a
    m &= ~b
    with pytest.warns(FutureWarning):
        m.obj.add_soft(a | b, 5)
    raw = m._top_id() + 1
    try:
        for dim in (-raw, raw):
            result = m.solve(solver=backend, incremental=incremental, assumptions=[dim])
            assert result.ok and result.cost == 5
            assert dim in result.raw_model
        assert m.bool("later").id > raw
    finally:
        m.close_incremental()


@pytest.mark.parametrize("backend", [CoreTrailSolver, RC2])
def test_raw_assumption_reserved_after_live_bind(backend):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= ~a
    m &= ~b
    try:
        assert m.solve(solver=backend, backend="maxsat").ok
        raw = m._top_id() + 1
        assert m.solve(assumptions=[-raw]).ok
        with pytest.warns(FutureWarning):
            m.obj.add_soft(a | b, 5)
        r = m.solve(assumptions=[-raw])
        assert r.ok and r.cost == 5
        relax = next(iter(m._inc_state.relaxation_ids))
        with pytest.raises(ValueError, match="relaxation variables"):
            m.solve(assumptions=[-relax])
        assert m.solve().cost == 5
    finally:
        m.close_incremental()


@pytest.mark.parametrize("backend", [CoreTrailSolver, RC2])
@pytest.mark.parametrize("incremental", [True, False])
def test_preloaded_solver_is_not_a_model_replay_target(backend, incremental):
    m = Model()
    x = m.bool("x")
    m &= x
    solver = backend()
    try:
        solver.add_clause([-x.id])
        with pytest.raises(ValueError, match="fresh solver instance"):
            m.solve(solver=solver, incremental=incremental, backend="maxsat")
    finally:
        m.close_incremental()
        solver.close()


@pytest.mark.parametrize(
    "route", ["sat", "one_shot", "live", "tier_incremental", "tier_stratified"]
)
def test_raw_assumptions_precede_deferred_hard_compilation(route):
    m = Model()
    m.set_auto_pb_commit(False)
    m.set_merge_pb_optimization(False)
    xs = [m.bool(f"x{i}") for i in range(5)]
    m &= sum(xs) <= 2
    raw = m._top_id() + 1
    kwargs = {}
    if route.startswith("tier_"):
        m.tier_obj.add(xs[0], tier=0)
        m.tier_obj.add(xs[1], tier=1)
        kwargs["lex_strategy"] = route.removeprefix("tier_")
    elif route != "sat":
        m.obj += xs[0]
        kwargs["incremental"] = route == "live"
    try:
        for sign in (-1, 1):
            # Two selected terms and a third forced false; raw is unrelated.
            r = m.solve(assumptions=[~xs[0], xs[1], xs[2], sign * raw], **kwargs)
            assert r.ok
            assert sign * raw in r.raw_model
    finally:
        m.close_incremental()


def test_bad_factory_does_not_close_another_models_live_solver():
    m = Model()
    x = m.bool("x")
    m.obj = x
    solver = CoreTrailSolver()
    try:
        assert m.solve(solver=solver).cost == 0
        other = Model()
        y = other.bool("y")
        other.obj = ~y
        with pytest.raises(ValueError, match="fresh instance"):
            other.solve(solver=lambda **kwargs: solver, incremental=False)
        assert m.solve(assumptions=[x]).cost == 1
    finally:
        m.close_incremental()
        solver.close()

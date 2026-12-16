import itertools

import pytest
from pysat.solvers import Solver

from hermax.encoder import ExactTotalizerPool


def assert_exact(solver, inputs, ranks, outputs, variables):
    for bits in itertools.product((False, True), repeat=len(variables)):
        assignment = dict(zip(variables, bits))
        fixed = [v if assignment[v] else -v for v in variables]
        count = sum(assignment[abs(v)] == (v > 0) for v in inputs)
        for rank, out in zip(ranks, outputs):
            truth = count >= rank
            if isinstance(out, bool):
                assert out is truth
            else:
                assert solver.solve(assumptions=fixed + [out if truth else -out])
                assert not solver.solve(assumptions=fixed + [-out if truth else out])


def test_sparse_exact_and_persistent_branches():
    pool = ExactTotalizerPool()
    a = pool.count([1, -2, 1])
    b = a.extend([3])
    c = a.merge(b)
    d = pool.count([])
    with Solver() as solver:
        for obj, inputs in [
            (a, [1, -2, 1]),
            (b, [1, -2, 1, 3]),
            (c, [1, -2, 1, 1, -2, 1, 3]),
            (d, []),
        ]:
            for ranks in [(obj.size, 0), (1, 2), tuple(range(-1, obj.size + 2))]:
                delta = obj.thresholds(ranks, top_id=3)
                solver.append_formula(delta.clauses)
                assert_exact(solver, inputs, ranks, delta.outputs, [1, 2, 3])
                cached = obj.thresholds(ranks, top_id=delta.top_id)
                assert cached.outputs == delta.outputs
                assert not len(cached.clauses)


def test_native_sparse_growth_and_namespace():
    pool = ExactTotalizerPool()
    a = pool.count(range(1, 1001))
    delta = a.thresholds([999], top_id=2000)
    assert len(delta.clauses) < 8000
    assert delta.top_id - 2000 < 2100
    assert 999 <= max(delta.dependencies) <= 1000
    assert all(abs(v) <= delta.top_id for row in delta.clauses for v in row)
    b = a.extend([delta.top_id + 1])
    new = b.thresholds([999], top_id=delta.top_id + 1)
    assert delta.outputs[0] in new.dependencies
    assert a.thresholds([999]).outputs == delta.outputs
    assert new.first_id > delta.top_id


def test_publication_failure_does_not_commit():
    pool = ExactTotalizerPool()
    a = pool.count([1, 2, 3])
    seen = []

    def fail(delta):
        seen.append(delta)
        raise RuntimeError("publication failed")

    with pytest.raises(RuntimeError, match="publication failed"):
        a.thresholds([2], top_id=10, publish=fail)
    delta = a.thresholds([2], top_id=seen[0].top_id)
    assert len(delta.clauses)
    assert delta.first_id > seen[0].top_id
    assert a.thresholds([2]).outputs == delta.outputs


def test_validation_and_independent_pool():
    pool = ExactTotalizerPool()
    with pytest.raises(ValueError):
        pool.count([0])
    with pytest.raises(TypeError):
        pool.count([True])
    a = pool.count([1])
    with pytest.raises(ValueError):
        a.merge(ExactTotalizerPool().count([2]))
    with pytest.raises(TypeError):
        a.thresholds([True])
    with pytest.raises(TypeError):
        a.thresholds([1.5])
    with pytest.raises(ValueError):
        a.thresholds([1], top_id=-1)


def test_native_plan_is_transactional_and_checks_epoch():
    import hermax_pycard as native

    pool = native._exact_pool()
    root = native._exact_root(pool, [1, 2, 3])
    first = native._exact_prepare(pool, root, [2], 3)
    second = native._exact_prepare(pool, root, [2], 3)
    assert first[1] == second[1]
    native._exact_commit(first[0])
    with pytest.raises(ValueError, match="Stale"):
        native._exact_commit(second[0])
    cached = native._exact_prepare(pool, root, [2], first[4])
    assert cached[1] == first[1]
    assert len(cached[2]) == 0
    native._exact_commit(cached[0])


def test_reentrant_publication_is_rejected():
    pool = ExactTotalizerPool()
    count = pool.count([1, 2, 3])

    def publish(delta):
        with pytest.raises(RuntimeError, match="already in progress"):
            count.thresholds([1])
        with pytest.raises(RuntimeError, match="already in progress"):
            count.extend([4])

    delta = count.thresholds([2], publish=publish)
    assert count.thresholds([2]).outputs == delta.outputs

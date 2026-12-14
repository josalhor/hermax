import itertools
import warnings

import pytest
from pysat.solvers import Solver
from pysat.examples.rc2 import RC2
from hermax.model import Model, ClauseGroup


@pytest.mark.parametrize("weighted", [False, True])
@pytest.mark.parametrize("pre_realize", [False, True])
def test_model_relative_reification_export(weighted, pre_realize):
    model = Model()
    bits = [model.bool() for _ in range(6)]
    flag = model.bool()
    expression = sum((i + 2) * b for i, b in enumerate(bits)) if weighted else sum(bits)
    bound = 10 if weighted else 1
    group = (expression <= bound).iff(flag)
    if pre_realize:
        list(group.iter_enforcement_dimacs())
        with Solver(bootstrap_with=model.to_cnf().clauses) as solver:
            for values in itertools.product((False, True), repeat=6):
                fixed = [bit.id if v else -bit.id for bit, v in zip(bits, values)]
                assert solver.solve(assumptions=fixed + [flag.id])
                assert solver.solve(assumptions=fixed + [-flag.id])
    model &= group
    with Solver(bootstrap_with=model.to_cnf().clauses) as solver:
        for values in itertools.product((False, True), repeat=6):
            truth = (
                sum((i + 2) * v for i, v in enumerate(values)) if weighted else sum(values)
            ) <= bound
            fixed = [bit.id if v else -bit.id for bit, v in zip(bits, values)]
            assert solver.solve(assumptions=fixed + [flag.id if truth else -flag.id])
            assert not solver.solve(assumptions=fixed + [-flag.id if truth else flag.id])


@pytest.mark.parametrize("kind", ["plain", "reified", "structural"])
def test_group_raw_iteration_warns_and_preserves_rows(kind):
    model = Model()
    bits = [model.bool() for _ in range(6)]
    if kind == "plain":
        group = (sum(bits) <= 1).clauses()
    elif kind == "reified":
        group = (sum(bits) == 1).iff(model.bool())
    else:
        model &= sum(bits) <= 1
        group = (sum((i + 1) * b for i, b in enumerate(bits)) <= 7).clauses()
    expected = list(group.iter_enforcement_dimacs())
    with pytest.warns(UserWarning, match="ClauseGroup is model-relative") as caught:
        assert list(group) == expected
    assert len(caught) == 1
    assert caught[0].filename == __file__
    with pytest.warns(UserWarning, match="ClauseGroup is model-relative") as caught:
        assert list(group.iter_dimacs()) == expected
    assert len(caught) == 1
    assert caught[0].filename == __file__
    assert len(expected) == len(group)


def test_posting_with_pending_structural_context():
    model = Model()
    bits = [model.bool() for _ in range(6)]
    model &= sum(bits) <= 1
    group = (sum((i + 1) * b for i, b in enumerate(bits)) <= 3).clauses()
    model &= group
    with Solver(bootstrap_with=model.to_cnf().clauses) as solver:
        for values in itertools.product((False, True), repeat=6):
            fixed = [b.id if v else -b.id for b, v in zip(bits, values)]
            assert solver.solve(assumptions=fixed) == (
                sum(values) <= 1 and sum((i + 1) * v for i, v in enumerate(values)) <= 3
            )


def test_posted_weighted_export_preserves_objective():
    model = Model()
    bits = [model.bool() for _ in range(6)]
    flag = model.bool()
    model.obj += ~flag
    for bit in bits:
        model &= ~bit
    base = model.to_wcnf()
    with RC2(base.to_pysat()) as solver:
        assert solver.compute() is not None
        assert solver.cost == 0
    model &= (sum(bits) == 1).iff(flag)
    wcnf = model.to_wcnf()
    with RC2(wcnf.to_pysat()) as solver:
        assert solver.compute() is not None
        assert solver.cost == sum(wcnf.wght)


def test_model_relative_group_cannot_be_copied_to_other_model():
    left, right = Model(), Model()
    a, b = left.bool(), left.bool()
    right.bool()
    right.bool()
    with pytest.raises(ValueError):
        ClauseGroup(right, a & b)


def test_model_posting_and_explicit_inspection_do_not_warn():
    model = Model()
    bits = [model.bool() for _ in range(6)]
    flag = model.bool()
    group = (sum(bits) == 1).iff(flag)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "error", message="ClauseGroup is model-relative", category=UserWarning
        )
        rows = list(group.iter_enforcement_dimacs())
        assert rows
        model &= group
        assert model.solve().ok
        assert len(model.to_cnf().clauses) > len(rows)


def test_legacy_iteration_preserves_deferred_storage_snapshot():
    model = Model()
    a, b = model.bool(), model.bool()
    group = (a + b <= 1).iff(model.bool())
    before = list(group.iter_enforcement_dimacs())
    with pytest.warns(UserWarning, match="ClauseGroup is model-relative"):
        iterator = iter(group)
    group.extend(a, inplace=True)
    assert list(iterator) == before
    assert list(group.iter_enforcement_dimacs()) == before + [(a.id,)]

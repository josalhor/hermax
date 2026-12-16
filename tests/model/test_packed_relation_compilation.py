import itertools

import pytest
from pysat.solvers import Solver
from hermax.model import ClauseGroup, IntRelation, Model


@pytest.mark.parametrize("reserve", [False, True])
def test_group_copy_preserves_reserved_id_policy_and_snapshot(reserve):
    m = Model()
    huge = 2**80
    source = ClauseGroup(m, [(huge, -huge), ()], reserve_aux_ids=False)
    copy = ClauseGroup(m, source, reserve_aux_ids=reserve)
    assert m._top_id() == (huge if reserve else 0)
    source.extend(m.bool(), inplace=True)
    assert list(copy.iter_enforcement_dimacs()) == [(huge, -huge), ()]
    assert len(source) == 3


def test_copy_of_deferred_group_realizes_and_preserves_rows():
    m = Model()
    bits = [m.bool() for _ in range(6)]
    flag = m.bool()
    source = (sum(bits) == 1).iff(flag)
    copy = ClauseGroup(m, source)
    assert list(copy.iter_enforcement_dimacs()) == list(source.iter_enforcement_dimacs())
    m &= copy
    f = m.to_cnf()
    with Solver(name="g4", bootstrap_with=f.clauses) as solver:
        for values in itertools.product((0, 1), repeat=6):
            assumptions = [b.id if v else -b.id for b, v in zip(bits, values)]
            truth = sum(values) == 1
            assert solver.solve(assumptions=assumptions + [flag.id if truth else -flag.id])
            assert not solver.solve(assumptions=assumptions + [-flag.id if truth else flag.id])


@pytest.mark.parametrize("threshold", [None, 2])
def test_relation_copy_preserves_reification_and_does_not_mutate_source(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    m.set_strict_compilation(True)
    x, y = m.int("x", -2, 3), m.int("y", 1, 6)
    flag = m.bool()
    with m.physical_inspection():
        source = x._order_implications(y)
    rows = list(source.iter_enforcement_dimacs())
    relation = IntRelation(m, source, x, y, "<=")
    source.extend(m.bool(), inplace=True)
    assert list(relation.iter_enforcement_dimacs()) == rows
    before = m._top_id(), len(m._hard)
    m &= relation.iff(flag)
    assert (m._top_id(), len(m._hard)) == before
    assert m._semantic.session.pending
    f = m.to_cnf()
    with Solver(name="g4", bootstrap_with=f.clauses) as solver:
        for a, b in itertools.product(range(x.lb, x.ub + 1), range(y.lb, y.ub + 1)):
            assumptions = [
                m._lit_to_dimacs(lit) for lit in x._exact_value_atoms(a) + y._exact_value_atoms(b)
            ]
            assert solver.solve(assumptions=assumptions + [flag.id if a <= b else -flag.id])
            assert not solver.solve(assumptions=assumptions + [-flag.id if a <= b else flag.id])

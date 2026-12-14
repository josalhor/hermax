import itertools

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import encode_amo


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize("count", [0, 1, 2, 5, 6, 7, 8, 9, 10, 16, 32, 1024])
def test_automatic_amo_size_and_reserved_ids(count, equality):
    cnf = encode_amo(list(range(1, count + 1)), top_id=2000, equality=equality)
    cutoff = 5 if equality else 6
    if count <= cutoff:
        assert cnf.nv == 2000
        assert len(cnf.clauses) == count * (count - 1) // 2 + equality
    elif (equality and count in (6, 7, 8)) or (not equality and count in (7, 8, 9, 10)):
        auxiliary, clauses = (
            {6: (1, 14), 7: (1, 18), 8: (2, 21)}
            if equality
            else {7: (1, 17), 8: (2, 20), 9: (2, 24), 10: (3, 27)}
        )[count]
        assert cnf.nv == 2000 + auxiliary
        assert len(cnf.clauses) == clauses
    elif count == 1024:
        assert cnf.nv == 2000 + 126
        assert len(cnf.clauses) == 2298
    else:
        assert cnf.nv == 2000 + count - 1
        assert len(cnf.clauses) == 3 * count - 3
    assert all(
        0 < abs(lit) <= count or 2000 < abs(lit) <= cnf.nv
        for clause in cnf.clauses
        for lit in clause
    )


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize("count", [2, 5, 6, 7, 8])
def test_automatic_amo_preserves_complete_input_propagation(count, equality):
    cnf = encode_amo(list(range(1, count + 1)), top_id=count, equality=equality)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product([-1, 0, 1], repeat=count):
            assumptions = [i * value for i, value in enumerate(values, 1) if value]
            selected, unknown = values.count(1), values.count(0)
            expected_ok = selected <= 1 and (not equality or selected + unknown >= 1)
            ok, propagated = solver.propagate(assumptions=assumptions)
            assert ok == expected_ok
            if ok:
                expected = set(assumptions)
                if selected == 1:
                    expected.update(-i for i, value in enumerate(values, 1) if value == 0)
                elif equality and unknown == 1:
                    expected.update(i for i, value in enumerate(values, 1) if value == 0)
                assert {lit for lit in propagated if abs(lit) <= count} == expected


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize(
    "lits", [[1, -2, 3, -4, 5, -6, 7, -8], [1, 1, 2], [1, -1, 2], [1, -2, -2, 3, 4, 5, 6, 7]]
)
def test_automatic_amo_signed_and_repeated_literals(lits, equality):
    count = max(map(abs, lits))
    cnf = encode_amo(lits, top_id=count, equality=equality)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product([False, True], repeat=count):
            selected = sum(
                values[abs(lit) - 1] if lit > 0 else not values[-lit - 1] for lit in lits
            )
            assumptions = [i if value else -i for i, value in enumerate(values, 1)]
            assert solver.solve(assumptions=assumptions) == (
                selected == 1 if equality else selected <= 1
            )


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize("selected", [None, 0, 3, 6])
def test_counter_helpers_have_a_unique_assignment(equality, selected):
    cnf = encode_amo(list(range(1, 8)), top_id=20, equality=equality)
    assumptions = [i + 1 if i == selected else -(i + 1) for i in range(7)]
    with Solver(bootstrap_with=cnf.clauses) as solver:
        if equality and selected is None:
            assert not solver.solve(assumptions=assumptions)
            return
        assert solver.solve(assumptions=assumptions)
        helpers = [lit for lit in solver.get_model() if abs(lit) > 20]
        assert len(helpers) == 1
        solver.add_clause([-lit for lit in helpers])
        assert not solver.solve(assumptions=assumptions)


@pytest.mark.parametrize("lits", [[0], [True], [1 << 40], [-(1 << 31)]])
def test_native_amo_rejects_invalid_literal_ids(lits):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        encode_amo(lits, top_id=0)


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize(
    "lits,expected",
    [
        ([1, -1], []),
        ([1, -1, 2, -3], [[-2], [3]]),
        ([1, 2, 1, -1], [[-2], [-1]]),
        ([1, -1, 2, -2], [[-2], [2]]),
        ([1, -2, 3, 4, 5, 6, 7, -1], [[2], [-3], [-4], [-5], [-6], [-7]]),
        ([1, -1, -1, 2, 3, 4, 5, 6], [[1], [-2], [-3], [-4], [-5], [-6]]),
    ],
)
def test_complementary_amo_has_only_necessary_units(lits, expected, equality):
    cnf = encode_amo(lits, top_id=50, equality=equality)
    assert cnf.nv == 50
    assert list(map(list, cnf.clauses)) == expected
    n = max(map(abs, lits))
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product([False, True], repeat=n):
            count = sum(values[abs(lit) - 1] == (lit > 0) for lit in lits)
            assumptions = [i if value else -i for i, value in enumerate(values, 1)]
            assert solver.solve(assumptions=assumptions) == (count == 1 if equality else count <= 1)


@pytest.mark.parametrize("equality", [False, True])
def test_closed_product_signed_partial_row(equality):
    lits = [i if i % 2 else -i for i in range(1, 250)]
    cnf = encode_amo(lits, top_id=249, equality=equality)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        assert solver.solve(assumptions=[-lit for lit in lits]) == (not equality)
        assert not solver.solve(assumptions=[lits[0], lits[-1]])
        ok, fixed = solver.propagate(assumptions=[lits[-1]])
        assert ok and set(-lit for lit in lits[:-1]) <= set(fixed)
        if equality:
            assert lits[-1] in solver.propagate(assumptions=[-lit for lit in lits[:-1]])[1]

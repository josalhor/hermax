import itertools
import pytest
from pysat.solvers import Solver
from hermax.model import Model


def test_reified_lex_shares_one_suffix_circuit():
    m = Model()
    left = m.int_vector("left", 16, 0, 100)
    right = m.int_vector("right", 16, 0, 100)
    flag = m.bool("flag")
    before = len(m.to_cnf().clauses)
    m &= left.lexicographic_less_than(right).iff(flag)
    cnf = m.to_cnf()
    assert len(cnf.clauses) - before < 7000
    assert cnf.nv - 3201 <= 16


@pytest.mark.parametrize("mode", ["post", "iff", "gated_iff", "implies"])
def test_lex_suffix_matches_different_integer_domains(mode):
    m = Model()
    left = m.int_vector("left", 2, -1, 1)
    right = m.int_vector("right", 2, 0, 2)
    flag, gate = m.bool("flag"), m.bool("gate")
    comparison = left.lexicographic_less_than(right)
    if mode == "gated_iff":
        comparison = comparison.only_if(gate)
    m &= (
        comparison
        if mode == "post"
        else comparison.implies(flag)
        if mode == "implies"
        else comparison.iff(flag)
    )
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        for av, bv, on, gv in itertools.product(
            itertools.product(range(-1, 2), repeat=2),
            itertools.product(range(3), repeat=2),
            (False, True),
            (False, True),
        ):
            assumptions = []
            for vector, values in ((left, av), (right, bv)):
                for variable, value in zip(vector, values):
                    assumptions.extend(
                        m._lit_to_dimacs(variable >= k)
                        if value >= k
                        else -m._lit_to_dimacs(variable >= k)
                        for k in range(variable.lb + 1, variable.ub + 1)
                    )
            assumptions.extend([flag.id if on else -flag.id, gate.id if gv else -gate.id])
            truth = av < bv
            expected = (
                truth
                if mode == "post"
                else (not truth or on)
                if mode == "implies"
                else on == ((not gv or truth) if mode == "gated_iff" else truth)
            )
            assert solver.solve(assumptions=assumptions) == expected


def test_impossible_suffix_forces_strict_first_comparison():
    m = Model()
    left = m.int_vector("left", 2, 0, 10)
    right = m.int_vector("right", 2, 0, 10)
    m &= left.lexicographic_less_than(right)
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        assumptions = [
            m._lit_to_dimacs(left[0] >= 4),
            m._lit_to_dimacs(left[1] >= 7),
            m._lit_to_dimacs(right[1] <= 6),
        ]
        ok, forced = solver.propagate(assumptions=assumptions)
        assert ok
        assert m._lit_to_dimacs(right[0] >= 5) in forced


def test_repeated_reification_reuses_suffix_definition():
    m = Model()
    left = m.int_vector("left", 4, 0, 5)
    right = m.int_vector("right", 4, 0, 5)
    first, second = m.bool("first"), m.bool("second")
    comparison = left.lexicographic_less_than(right)
    m &= comparison.iff(first)
    m.compile()
    before = m._top_id(), len(m.to_cnf().clauses)
    m &= comparison.iff(second)
    m.compile()
    after = m._top_id(), len(m.to_cnf().clauses)
    assert after[0] == before[0]
    assert after[1] == before[1] + 2


def test_strict_chain_infeasibility_is_guarded():
    m = Model()
    xs = m.int_vector("xs", 3, 0, 1)
    flag = m.bool()
    m &= m.lex_chain([[x] for x in xs], strict=True).iff(flag)
    assert m.solve(assumptions=[~flag, xs[0] == 1]).ok
    assert not m.solve(assumptions=[flag]).ok


@pytest.mark.parametrize("bounds", [((-2, 4), (0, 3)), ((0, 4), (0, 4)), ((-3, 0), (0, 3))])
@pytest.mark.parametrize("negative", [False, True])
def test_suffix_direct_ladder_rows_match_guarded_relations(monkeypatch, bounds, negative):
    from hermax.model import IntVar
    from hermax.model.globals.ordering import _suffix

    m = Model()
    m.set_integer_binary_threshold(None)
    a, b = [m.int(name, *domain) for name, domain in zip(("a", "b"), bounds)]
    following = m.bool("following")
    if negative:
        following = ~following
    m.compile()

    def reject(*args):
        raise AssertionError("built a reifiable relation for enforcement-only suffix")

    with m.physical_inspection(), monkeypatch.context() as patch:
        patch.setattr(m._semantic, "emitting", True)
        with monkeypatch.context() as direct:
            direct.setattr(IntVar, "_relop_intvar", reject)
            signal = _suffix(m, a, b, following)
        actual = list(m._definitions.pending[signal.id]._enforcement_rows())
        expected = [
            row
            for term in (
                (a <= b).only_if(signal),
                (a >= b).only_if(~signal),
                (a < b).only_if(signal).only_if(~following),
                (a > b).only_if(~signal).only_if(following),
            )
            for row in term._enforcement_rows()
        ]
        assert actual == expected
    m.compile()
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for av, bv, on in itertools.product(
            range(a.lb, a.ub + 1), range(b.lb, b.ub + 1), (False, True)
        ):
            fixed = [
                *a._exact_value_dims(av),
                *b._exact_value_dims(bv),
                m._lit_to_dimacs(following if on else ~following),
            ]
            truth = av < bv or (av == bv and on)
            output = signal.id if truth else -signal.id
            assert solver.solve(assumptions=fixed + [output])
            assert not solver.solve(assumptions=fixed + [-output])

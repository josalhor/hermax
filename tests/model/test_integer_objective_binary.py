import pytest
from pysat.solvers import Solver

from hermax.model import Model


@pytest.mark.parametrize(
    "width,cached,binary",
    [(15, True, False), (16, True, True), (31, False, False), (32, False, True)],
)
@pytest.mark.parametrize("style", ["direct", "expression", "set", "tier"])
def test_integer_objective_cutoffs(width, cached, binary, style):
    m = Model()
    x = m.int("x", 0, width)
    if cached:
        with m.physical_inspection():
            x._get_binary_view()
    if style == "direct":
        m.obj += x
    elif style == "expression":
        m.obj += 3 * x
    elif style == "set":
        m.obj = x
    else:
        m.tier_obj.add(x, weight=1, tier=0)
    m.compile()
    assert (x._binary_view is not None) == (cached or binary)
    if style == "tier":
        count = len(m.tier_obj._tiers[0]["lit_weights"])
    else:
        count = sum(w > 0 for w, _ in m._soft)
    assert count == (width.bit_length() if binary else width)


@pytest.mark.parametrize("lb", [-5, 0, 7])
@pytest.mark.parametrize("coefficient", [-3, 2])
def test_binary_objective_exact_cost_for_every_value(lb, coefficient):
    m = Model()
    x = m.int("x", lb, lb + 32)
    b = m.bool("b")
    m.obj += 2 * (coefficient * x + 5 * b + 9)
    cnf = m.to_wcnf()
    assert x._binary_view is not None
    with Solver(bootstrap_with=cnf.hard) as solver:
        for value in range(x.lb, x.ub + 1):
            for boolean in (False, True):
                assumptions = [
                    lit.id if i < value - lb else -lit.id for i, lit in enumerate(x._threshold_lits)
                ]
                assumptions.append(b.id if boolean else -b.id)
                assert solver.solve(assumptions=assumptions)
                assignment = set(solver.get_model())
                cost = m._objective_constant + sum(
                    w for w, clause in m._soft if not any(lit in assignment for lit in clause)
                )
                assert cost == 2 * (coefficient * value + 5 * boolean + 9)


def test_partial_threshold_expression_keeps_its_meaning():
    m = Model()
    x = m.int("x", 0, 32)
    m.obj += x >= 5
    m.compile()
    assert x._binary_view is None
    assert len(m._soft) == 1


@pytest.mark.parametrize("cached,width", [(False, 32), (True, 16)])
@pytest.mark.parametrize("style", ["add", "set"])
def test_opposite_polarities_do_not_disguise_an_incomplete_threshold_chain(cached, width, style):
    m = Model()
    x = m.int("x", -3, width - 3)
    if cached:
        with m.physical_inspection():
            x._get_binary_view()
    expression = sum((x >= k) - ~(x >= k) for k in range(x.lb + 1, x.lb + width // 2 + 1))
    if style == "add":
        m.obj += expression
    else:
        m.obj = expression
    formula = m.to_wcnf()
    with Solver(bootstrap_with=formula.hard) as solver:
        for value in range(x.lb, x.ub + 1):
            fixed = [m._lit_to_dimacs(lit) for lit in x._exact_value_atoms(value)]
            assert solver.solve(assumptions=fixed)
            assignment = set(solver.get_model())
            cost = m._objective_constant + sum(
                w
                for w, clause in zip(formula.wght, formula.soft)
                if not any(lit in assignment for lit in clause)
            )
            expected = 2 * min(value - x.lb, width // 2) - width // 2
            assert cost == expected, value


def test_complete_chain_with_mixed_polarities_still_uses_binary_objective():
    m = Model()
    x = m.int("x", 0, 32)
    # This is specifically a complete *physical* threshold-chain rewrite.
    m.compile()
    expression = sum((x >= k) if k % 2 else -1 * ~(x >= k) for k in range(1, 33))
    m &= x == 20
    m.obj = expression
    m.compile()
    assert x._binary_view is not None
    result = m.solve()
    assert result.ok and result.cost == result[expression] == 4


def test_binary_objective_reuses_view_and_realizes_channel():
    m = Model()
    x = m.int("x", 0, 16)
    with m.physical_inspection():
        bits = x._get_binary_view()
    top = m._top_id()
    m.obj += x
    m.compile()
    assert x._binary_view is bits
    assert m._top_id() == top
    assert all(bit in m._realized_literal_defs for bit in bits[:-1])
    assert bits[-1] == x._threshold_ids()[15]
    m &= x >= 13
    result = m.solve()
    assert result.ok and result[x] == 13 and result.cost == 13


def test_binary_objective_replacement_and_clear():
    m = Model()
    x = m.int("x", 0, 32)
    m &= x >= 13
    m.obj = x
    assert m.solve().cost == 13
    m.obj = -2 * x + 7
    result = m.solve()
    assert result[x] == 32 and result.cost == -57
    m.obj.clear()
    assert not any(w > 0 for w, _ in m._soft)


def test_nonuniform_threshold_cost_is_not_rewritten():
    m = Model()
    x = m.int("x", 0, 32)
    m.compile()
    m.obj += x + 3 * (x >= 5)
    m.compile()
    assert x._binary_view is None
    assert len(m._soft) == 32


def test_tier_binary_objective_solves_with_shifted_bound():
    m = Model()
    x = m.int("x", -7, 25)
    m &= x >= 13
    m.tier_obj.add(x, weight=2, tier=0)
    result = m.solve()
    assert result.ok and result[x] == 13


@pytest.mark.parametrize("lb,width,cached", [(-7, 32, False), (5, 64, False), (9, 16, True)])
@pytest.mark.parametrize("style", ["add", "set", "tier"])
def test_direct_integer_objective_preserves_lazy_thresholds(lb, width, cached, style):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", lb, lb + width)
    if cached:
        with m.physical_inspection():
            x._get_binary_view()
    if style == "add":
        handle = m.obj.add(x, weight=3)
        m.obj.update(handle, weight=2)
    elif style == "set":
        m.obj = x
    else:
        m.tier_obj.add(x, weight=2, tier=0)
    if not cached:
        assert x._encoding_pending
    m.compile()
    assert set(x._threshold_lits._cache) <= {(1 << (width.bit_length() - 1)) - 1}
    if style != "tier":
        m.to_wcnf()
        assert set(x._threshold_lits._cache) <= {(1 << (width.bit_length() - 1)) - 1}
        result = m.solve()
        assert result[x] == lb
        assert result.cost == lb * (2 if style == "add" else 1)


@pytest.mark.parametrize("lb,width", [(-11, 32), (7, 1000)])
def test_direct_integer_objective_has_identical_cnf_to_expanded_objective(lb, width):
    formulas = []
    for expanded in (True, False):
        m = Model()
        x = m.int("x", lb, lb + width)
        if expanded:
            with m.physical_inspection():
                expr = x._as_pbexpr()
        else:
            expr = x
        m.obj += expr
        formula = m.to_wcnf()
        formulas.append(
            (formula.nv, formula.hard, formula.soft, formula.wght, m._objective_constant)
        )
    assert formulas[0] == formulas[1]

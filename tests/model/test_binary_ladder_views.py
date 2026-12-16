import itertools
import operator

import pytest

from hermax.model import Model
from hermax.model.globals.all_different import binary_bipartite_costs, prefer_binary_bipartite
from hermax.model.integer.binary import ladder_cost, ladder_ready, materialize_ladder
from hermax.model.compilation.semantic_compare import ShiftedOrderPlan, plan_comparison


@pytest.mark.parametrize(
    "size,values,selected",
    [
        (64, 64, True),
        (100, 100, True),
        (32, 64, False),
        (10, 10**6, False),
        (260, 260, False),
    ],
)
def test_binary_all_different_cost_policy(size, values, selected):
    m = Model()
    xs = m.int_vector("x", size, 0, values - 1)
    before = m._top_id()
    assert prefer_binary_bipartite(xs) is selected
    assert m._top_id() == before  # The decision itself cannot enumerate the domain.
    if size > 100:
        return
    m &= xs.all_different()
    m.compile()
    assert all(x.encoding == "binary" for x in xs)
    assert all(ladder_ready(x) is selected for x in xs)
    if not selected:
        assert all(x._binary_comparisons is None for x in xs)


def test_ladder_cost_includes_channel_and_matches_fresh_encoding():
    for backend, index in [("pairwise", 0), ("auto", 1)]:
        m = Model()
        xs = m.int_vector("x", 64, 0, 63)
        estimated = binary_bipartite_costs(xs)[index]
        before = len(m.to_cnf().clauses)
        m &= xs.all_different(backend=backend)
        assert len(m.to_cnf().clauses) - before == estimated
        assert all(ladder_ready(x) is (backend == "auto") for x in xs)


@pytest.mark.parametrize("width", [1, 3, 5, 15, 63, 99])
def test_ladder_completion_cost_is_conservative_and_reuses_existing_predicates(width):
    for partial in (False, True):
        m = Model()
        m.set_integer_binary_threshold(2)
        x = m.int("x", -7, width - 7)
        if partial:
            old = x >= x.lb + (width + 1) // 2
        before = len(m.to_cnf().clauses)
        estimate = ladder_cost(x)
        with m.physical_inspection():
            materialize_ladder(x)
        after = len(m.to_cnf().clauses)
        assert after - before <= estimate
        if not partial:
            assert after - before == estimate
        assert ladder_ready(x) and ladder_cost(x) == 0
        if partial:
            assert (x >= x.lb + (width + 1) // 2) is old
        top = m._top_id()
        materialize_ladder(x)
        assert m._top_id() == top
        assert len(m.to_cnf().clauses) == after


def test_existing_ladder_can_change_cost_decision_without_changing_primary_bits():
    m = Model()
    xs = m.int_vector("x", 40, 0, 63)
    assert not prefer_binary_bipartite(xs)
    for x in xs:
        with m.physical_inspection():
            materialize_ladder(x)
    assert prefer_binary_bipartite(xs)
    bits = [x._binary_view for x in xs]
    predicates = [x >= 32 for x in xs]
    m &= xs.all_different()
    assert all(x._binary_view is b and x.encoding == "binary" for x, b in zip(xs, bits))
    assert all((x >= 32) is lit for x, lit in zip(xs, predicates))


@pytest.mark.parametrize(
    "op", [operator.eq, operator.ne, operator.lt, operator.le, operator.gt, operator.ge]
)
@pytest.mark.parametrize("target", [-9, 0, 1, 9])
def test_ready_shifted_comparisons_reified_with_guard(op, target):
    m = Model()
    m.set_integer_binary_threshold(2)
    x, y = m.int("x", -2, 1), m.int("y", 1, 5)
    guard, truth = m.bool("guard"), m.bool("truth")
    for v in (x, y):
        with m.physical_inspection():
            materialize_ladder(v)
    c = op(x - y, target)
    assert isinstance(plan_comparison(m, c._lhs, c._op, c._rhs), ShiftedOrderPlan)
    m &= c.only_if(guard).iff(truth)
    for a, b, g in itertools.product(range(x.lb, x.ub + 1), range(y.lb, y.ub + 1), (False, True)):
        expected = not g or op(a - b, target)
        assumptions = [x == a, y == b, guard if g else ~guard]
        r = m.solve(assumptions=[*assumptions, truth if expected else ~truth])
        assert r.ok and (r[x], r[y]) == (a, b)
        assert not m.solve(assumptions=[*assumptions, ~truth if expected else truth]).ok


def test_ladder_all_different_incremental_reification_and_alias_reuse():
    m = Model()
    m.set_integer_binary_threshold(2)
    xs = m.int_vector("x", 5, -2, 2)
    flag = m.bool("different")
    # A cached exact predicate must keep its identity and semantics.
    prior = xs[0] == -1
    assert m.solve().ok
    # This small group does not justify materializing the ladder from scratch.
    # Make the order predicates available before exercising the cheaper route.
    for x in xs:
        with m.physical_inspection():
            materialize_ladder(x)
    assert prefer_binary_bipartite(xs)
    m &= xs.all_different().iff(flag)
    assert (xs[0] == -1) is prior
    alias = type(xs[0])._from_offset(xs[0], 5, "alias")
    assert (alias >= 4) is (xs[0] >= -1)
    assert (alias == 4) is prior
    for values, expected in [((-2, -1, 0, 1, 2), True), ((-2, -2, 0, 1, 2), False)]:
        assumptions = [x == v for x, v in zip(xs, values)]
        r = m.solve(assumptions=[*assumptions, flag if expected else ~flag])
        assert r.ok and r[list(xs)] == list(values) and r[alias] == values[0] + 5
        assert not m.solve(assumptions=[*assumptions, ~flag if expected else flag]).ok


def test_large_binary_all_different_reification_uses_shared_columns():
    m = Model()
    xs = m.int_vector("x", 64, 0, 63)
    flag = m.bool("different")
    m &= xs.all_different().iff(flag)
    m.compile()
    assert all(ladder_ready(x) for x in xs)
    for distinct in (False, True):
        values = list(range(64))
        if not distinct:
            values[-1] = values[-2]
        assumptions = [x == v for x, v in zip(xs, values)]
        result = m.solve(assumptions=[*assumptions, flag if distinct else ~flag])
        assert result.ok and result[list(xs)] == values
        assert not m.solve(assumptions=[*assumptions, ~flag if distinct else flag]).ok


def test_shifted_order_plan_handles_offsets_of_same_binary_owner():
    m = Model()
    m.set_integer_binary_threshold(2)
    x = m.int("x", -2, 4)
    alias = type(x)._from_offset(x, 7, "alias")
    with m.physical_inspection():
        materialize_ladder(x)
    top = m._top_id()
    m &= alias - x == 7
    assert m._top_id() == top
    assert m.solve().ok
    m &= alias - x <= 6
    assert m.solve().status == "unsat"


def test_hard_ladder_difference_skips_a_certified_two_edge_path():
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y, z = m.int_vector("v", 3, 0, 9)
    m &= x - y < 0
    m &= z - y >= 1
    before = len(m.to_cnf().clauses)
    m &= x - z <= -2
    assert len(m.to_cnf().clauses) == before
    assert not m.solve(assumptions=[x >= 5, z <= 6]).ok


def test_guarded_ladder_difference_cannot_certify_hard_relation():
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y, z = m.int_vector("v", 3, 0, 9)
    guard = m.bool()
    m &= (x - y <= -1).only_if(guard)
    m &= y - z <= -1
    m &= x - z <= -2
    assert not m.solve(assumptions=[~guard, x >= 5, z <= 6]).ok

import itertools

import pytest
from pysat.solvers import Solver

from hermax.model import Literal, Model


def test_lazy_thresholds_and_live_hard_bounds():
    m = Model()
    xs = list(m.bool_vector("x", 6))
    c = m.count(xs)
    assert c is not None
    initial = len(m._hard)
    lo = c <= 2
    assert isinstance(lo, Literal)
    assert len(m._hard) == initial
    assert (c <= 2) is lo
    try:
        assert m.solve(assumptions=[lo]).ok
        live = m._inc_state.sat_solver
        hi = c >= 4
        assert m.solve(assumptions=[hi]).ok
        assert not m.solve(assumptions=[lo, hi]).ok
        assert m._inc_state.sat_solver is live
        m &= c <= 3
        assert not m.solve(assumptions=[hi]).ok
        m &= c >= 3
        assert m.solve().ok
        assert not m.solve(assumptions=[lo]).ok
        assert m._inc_state.sat_solver is live
    finally:
        m.close_incremental()


def test_exact_predicates_and_persistent_branches():
    m = Model()
    x, y, z = m.bool_vector("x", 3)
    a = m.count([x, ~y])
    old = a >= 2
    b = a.extend([z])
    c = a.extend([x])
    d = b.merge(c)
    cases = [
        (a, lambda x, y, z: x + (not y), 2),
        (b, lambda x, y, z: x + (not y) + z, 3),
        (c, lambda x, y, z: 2 * x + (not y), 3),
        (d, lambda x, y, z: 3 * x + 2 * (not y) + z, 6),
        (m.count([]), lambda x, y, z: 0, 0),
        (m.count([x, ~x]), lambda x, y, z: 1, 2),
    ]
    predicates = []
    for count, value, n in cases:
        for k in range(-1, n + 2):
            for predicate, op in [
                (count >= k, lambda s, k: s >= k),
                (count <= k, lambda s, k: s <= k),
                (count > k, lambda s, k: s > k),
                (count < k, lambda s, k: s < k),
                (count == k, lambda s, k: s == k),
                (count != k, lambda s, k: s != k),
            ]:
                assert isinstance(predicate, Literal)
                predicates.append((predicate, value, k, op))
    assert (a >= 2) is old
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in itertools.product([False, True], repeat=3):
            fixed = [v.id if truth else -v.id for v, truth in zip([x, y, z], values)]
            for predicate, value, k, op in predicates:
                dim = m._lit_to_dimacs(predicate)
                truth = op(value(*values), k)
                assert solver.solve(assumptions=fixed + [dim if truth else -dim])
                assert not solver.solve(assumptions=fixed + [-dim if truth else dim])


def test_composition_and_objective():
    m = Model()
    xs = list(m.bool_vector("x", 4))
    c = m.count(xs)
    enabled = m.bool("enabled")
    flag = m.bool("flag")
    m &= (c == 2).iff(flag)
    m &= (c <= 1).only_if(enabled)
    m &= (c >= 2) | enabled
    m &= ~enabled
    m.obj += 20 * (c >= 3)
    try:
        result = m.solve()
        assert result.ok
        assert result.cost == 0
        assert result[flag]
        assert not m.solve(assumptions=[c >= 4, flag]).ok
        assert m.solve(assumptions=[c >= 4, ~flag]).cost == 20
    finally:
        m.close_incremental()


def test_validation_and_no_reencoding():
    m = Model()
    xs = list(m.bool_vector("x", 16))
    c = m.count(xs)
    other = Model()
    for inputs in ([other.bool()], [1], [True]):
        with pytest.raises((TypeError, ValueError)):
            c.extend(inputs)
    with pytest.raises(ValueError):
        c.merge(other.count([]))
    with pytest.raises(TypeError):
        c <= 1.5
    with pytest.raises(TypeError):
        c <= True
    p = c >= 2
    cnf1 = m.to_cnf()
    q = c >= 4
    cnf2 = m.to_cnf()
    assert cnf2.clauses[: len(cnf1.clauses)] == cnf1.clauses
    assert len(cnf2.clauses) > len(cnf1.clauses)
    assert (c >= 2) is p
    assert (c >= 4) is q
    assert m.to_cnf().clauses == cnf2.clauses


def test_long_extension_chain_and_unused_counts():
    m = Model()
    x = m.bool("x")
    c = m.count([x])
    top = m._top_id()
    for _ in range(1200):
        c = c.extend([x])
    assert c.size == 1201
    assert m._top_id() == top
    assert not len(m._hard)
    p = c >= 1
    assert not len(m._hard)
    try:
        assert m.solve(assumptions=[p, x]).ok
        assert not m.solve(assumptions=[p, ~x]).ok
        assert not m.solve(assumptions=[~p, x]).ok
        assert m.solve(assumptions=[~p, ~x]).ok
    finally:
        m.close_incremental()


def test_growth_after_maxsat_binding_and_new_variables():
    m = Model()
    xs = list(m.bool_vector("x", 5))
    c = m.count(xs)
    m.obj += 2 * (c >= 2)
    try:
        assert m.solve().cost == 0
        live = m._inc_state.ip_solver
        y = m.bool("y")
        grown = c.extend([y])
        p = grown >= 4
        m &= p.only_if(y)
        assert m.solve(assumptions=[y]).cost == 2
        assert m.solve(assumptions=[~y]).cost == 0
        assert m._inc_state.ip_solver is live
        m.close_incremental()
        assert m.solve(assumptions=[y]).cost == 2
    finally:
        m.close_incremental()


def test_extension_shares_previously_defined_thresholds():
    m = Model()
    xs = list(m.bool_vector("x", 8))
    a = m.count(xs)
    for k in range(1, a.size + 1):
        a.threshold(k)
    m.compile()
    y = m.bool("y")
    b = a.extend([y])
    top = m._top_id()
    before = len(m._hard)
    p = b >= 4
    assert m._top_id() == top + 1
    m.compile()
    assert len(m._hard) == before + 4
    assert p is b.threshold(4)


def test_packed_dependency_order_and_hidden_internal_ids():
    m = Model()
    xs = list(m.bool_vector("x", 8))
    a = m.count(xs)
    initial = len(m._lits_by_id)
    p = a >= 2
    assert len(m._lits_by_id) == initial + 1
    assert len(m._pending_literal_defs) > 1
    q = a >= 3
    r = m.count([p, q, xs[0]]) >= 2
    assert not len(m._hard)
    m &= r
    rows = len(m._hard)
    m.compile()
    assert len(m._hard) == rows
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in itertools.product((False, True), repeat=len(xs)):
            expected = (sum(values) >= 2) + (sum(values) >= 3) + values[0] >= 2
            fixed = [lit.id if v else -lit.id for lit, v in zip(xs, values)]
            assert solver.solve(assumptions=fixed) == expected


def test_native_publication_failure_can_retry(monkeypatch):
    from hermax.model.compilation.definitions import LiteralDefinitions

    m = Model()
    xs = list(m.bool_vector("x", 8))
    c = m.count(xs)

    def fail(*args):
        raise RuntimeError("publication failed")

    with monkeypatch.context() as patch:
        patch.setattr(LiteralDefinitions, "publish_packed", fail)
        with pytest.raises(RuntimeError, match="publication failed"):
            c.threshold(3)
    assert not m._pending_literal_defs
    failed_top = m._top_id()
    p = c.threshold(3)
    assert p.id > failed_top
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        assert not solver.solve(assumptions=[p.id] + [-x.id for x in xs])
        assert solver.solve(assumptions=[p.id] + [x.id for x in xs])


def test_exact_one_merge_caps_private_ranks_and_keeps_half_count_propagation():
    from hermax.model import sum_expr

    m = Model()
    xs = list(m.bool_vector("x", 4))
    left, right = m.count(xs[:2]), m.count(xs[2:])
    p, q = left.threshold(1), right.threshold(1)
    m.to_cnf()
    m &= sum_expr(xs) == 1
    total = left.merge(right)
    assert total._has_exact_one_scope()
    rank_two = total.threshold(2)
    assert total.threshold(2) is rank_two
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as solver:
        ok, propagated = solver.propagate(
            assumptions=[m._lit_to_dimacs(p), -m._lit_to_dimacs(rank_two)]
        )
        assert ok and -m._lit_to_dimacs(q) in propagated
    extended = total.extend([m.bool()])
    assert not extended._has_exact_one_scope()
    assert m.solve(assumptions=[extended >= 2]).ok
    assert not m.solve(assumptions=[extended >= 3]).ok
    assert not left.merge(left)._has_exact_one_scope()

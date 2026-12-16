"""Native deferred-PB regressions for certified cardinality simplification."""
from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.model import Model, sum_expr
from hermax.model.compilation import deferred_pb


def _extreme_model():
    m = Model()
    bits = list(m.bool_vector("x", 8))
    weights = (2, 3, 4, 4, 4, 7, 8, 9)
    m &= sum_expr(bits) == 3
    m &= sum_expr(w * x for w, x in zip(weights, bits)) == 9
    return m, bits, weights


def test_extreme_reduction_replaces_weighted_encoder(monkeypatch):
    planner = deferred_pb.plan_cardinality_extrema
    observed = []

    def track(entries):
        result = planner(entries)
        observed.append(result)
        return result

    monkeypatch.setattr(deferred_pb, "plan_cardinality_extrema", track)
    m, bits, weights = _extreme_model()
    cnf = m.to_cnf()
    assert any(observed)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in product((False, True), repeat=len(bits)):
            assumptions = [x.id if v else -x.id for x, v in zip(bits, values)]
            expected = sum(values) == 3 and sum(w * v for w, v in zip(weights, values)) == 9
            assert solver.solve(assumptions=assumptions) == expected

    monkeypatch.setattr(deferred_pb, "plan_cardinality_extrema", lambda entries: {})
    old, _, _ = _extreme_model()
    old_cnf = old.to_cnf()
    assert cnf.nv <= old_cnf.nv
    assert len(cnf.clauses) < len(old_cnf.clauses)


def test_duplicate_unconditional_pb_does_not_repeat_clauses():
    def compile_model(repeat):
        m = Model()
        bits = list(m.bool_vector("x", 8))
        for _ in range(repeat):
            m &= sum_expr((i + 1) * x for i, x in enumerate(bits)) <= 15
        return m.to_cnf()

    single, repeated = compile_model(1), compile_model(4)
    assert single.nv == repeated.nv
    assert len(single.clauses) == len(repeated.clauses)


def test_guarded_count_cannot_simplify_unconditional_weighted_row():
    m = Model()
    bits = list(m.bool_vector("x", 4))
    guard = m.bool("g")
    m &= (sum_expr(bits) == 2).only_if(guard)
    weights = (2, 3, 5, 7)
    m &= sum_expr(w * x for w, x in zip(weights, bits)) == 5
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for values in product((False, True), repeat=5):
            assumptions = [x.id if v else -x.id for x, v in zip([*bits, guard], values)]
            expected = sum(w * v for w, v in zip(weights, values)) == 5 and (
                not values[-1] or sum(values[:-1]) == 2
            )
            assert solver.solve(assumptions=assumptions) == expected


@pytest.mark.parametrize("op", ["==", "<=", ">="])
def test_nonextreme_shift_removes_terms_and_preserves_models(monkeypatch, op):
    planner = deferred_pb.plan_cardinality_extrema
    observed = []

    def track(entries):
        result = planner(entries)
        observed.extend(result.values())
        return result

    monkeypatch.setattr(deferred_pb, "plan_cardinality_extrema", track)
    m = Model()
    bits = list(m.bool_vector("x", 8))
    weights = (4, 4, 4, 7, 7, 7, 7, 7)
    m &= sum_expr(bits) == 3
    expr = sum_expr(w * x for w, x in zip(weights, bits))
    m &= {"==": lambda: expr == 18, "<=": lambda: expr <= 18,
          ">=": lambda: expr >= 18}[op]()
    cnf = m.to_cnf()
    assert any(r.residual is not None and len(r.residual[0]) == 5 for r in observed)
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for values in product((False, True), repeat=len(bits)):
            assumptions = [x.id if v else -x.id for x, v in zip(bits, values)]
            total = sum(w * v for w, v in zip(weights, values))
            expected = sum(values) == 3 and {
                "==": total == 18, "<=": total <= 18, ">=": total >= 18
            }[op]
            assert solver.solve(assumptions=assumptions) == expected
        if op == "==":
            ok, implied = solver.propagate(assumptions=[bits[3].id, bits[4].id])
            assert ok and {-x.id for x in bits[5:]} <= set(implied)

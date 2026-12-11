from __future__ import annotations

import pytest

from hermax.model import Model
from tests.model.test_soft_behavior import FakeIPSoft


def _solve_ok(m: Model):
    r = m.solve()
    assert r.ok
    return r


def test_float_weight_is_stored_without_precision_until_solver_selection_add_soft():
    m = Model()
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(a, 1.25)  # type: ignore[arg-type]
    assert m._soft[0][0] == 1.25


def test_default_coretrail_preserves_native_float_cost_without_precision():
    m = Model()
    a = m.bool("a")
    m &= a
    m.obj.add(a, weight=0.34545384753412)
    result = m.solve()
    assert result.ok
    assert result.cost == pytest.approx(0.34545384753412)
    assert result[a] is True


def test_float_objective_rejected_by_integer_only_solver_without_precision():
    from hermax.core.openwbo_py import OLLSolver

    m = Model()
    a = m.bool("a")
    m.obj.add(~a, weight=0.375)
    with pytest.raises(ValueError, match="does not support native floating-point weights"):
        m.solve(incremental=False, solver=OLLSolver)


def test_float_weight_stored_without_precision_obj_bucket():
    m = Model()
    a = m.bool("a")
    m.obj += 1.25 * a  # type: ignore[index]
    assert 1.25 in [w for w, _ in m._soft]


def test_integral_float_weight_stored_without_precision():
    m = Model()
    a = m.bool("a")
    m.obj.add(~a, weight=1.0)  # type: ignore[arg-type]
    assert 1.0 in [w for w, _ in m._soft]


def test_precision_allows_float_weights_and_rounds():
    m = Model()
    m.set_objective_precision(decimals=2)
    a = m.bool("a")
    b = m.bool("b")
    m.obj.add(~a, weight=1.25)
    m.obj.add(b, weight=3.50)
    # Stored in scaled integer units.
    assert sorted(w for w, _ in m._soft) == [125, 350]


def test_precision_applies_to_update_soft_weight():
    m = Model()
    m.set_objective_precision(decimals=2)
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 1.25)
    with pytest.warns(FutureWarning, match=r"update_soft\(\) is deprecated"):
        m.obj.update_soft(ref, 2.34)
    assert m._soft[0][0] == 234


def test_precision_change_rerounds_from_original_weights():
    m = Model()
    m.set_objective_precision(decimals=2)
    a = m.bool("a")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(a, 1.25)  # 125
    assert m._soft[0][0] == 125
    m.set_objective_precision(decimals=1)  # re-round 1.25 -> 1.2
    assert m._soft[0][0] == 12
    m.set_objective_precision(decimals=3)  # re-round 1.25 -> 1.250
    assert m._soft[0][0] == 1250


def test_precision_one_shot_solver_cost_is_descaled_float_real_solver():
    m = Model()
    m.set_objective_precision(decimals=2)
    a = m.bool("a")
    b = m.bool("b")
    # Force both softs to be violated.
    m &= ~a
    m &= b
    m.obj.add(~a, weight=1.25)
    m.obj.add(b, weight=3.50)
    # One-shot solve path uses real Hermax RC2-based backend.
    r = m.solve(incremental=False)
    assert isinstance(r.cost, float)
    assert r.cost == pytest.approx(4.75, abs=1e-9)


def test_precision_works_with_incremental_ipamir_updates():
    m = Model()
    m.set_objective_precision(decimals=2)
    a = m.bool("a")
    s = FakeIPSoft()
    m.solve(backend="maxsat", solver=s)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(a, 1.25)
    assert s.soft_updates[-1][1] == 125
    m.obj.update(ref, weight=3.50)
    assert s.soft_updates[-1][1] == 350


@pytest.mark.parametrize("coefficient", [3.5, 1e-13])
def test_float_term_builds_but_pb_compare_fails_on_compile(coefficient):
    m = Model()
    b = m.bool("b")
    x = m.int("x", 0, 5)
    pb = coefficient * b + x <= 2
    # Construction should succeed; compile should fail.
    with pytest.raises(ValueError, match="integer coefficients"):
        m &= pb


def test_float_objective_expr_accepts_native_weights_and_precision():
    m = Model()
    b = m.bool("b")
    m.obj = 3.5 * b
    assert m.to_wcnf().wght == [3.5]

    m2 = Model()
    m2.set_objective_precision(decimals=2)
    b2 = m2.bool("b")
    m2.obj = 3.5 * b2
    r = _solve_ok(m2)
    assert r[b2] is False
    assert r.cost == pytest.approx(0.0, abs=1e-9)


def test_objective_expression_precision_scaling_soundness():
    m = Model()
    m.set_objective_precision(decimals=2)
    x = m.bool("x")
    m &= x
    m.obj += 1.25 * x
    res = m.solve()
    assert res.ok
    assert res[x] is True
    assert res.cost == pytest.approx(1.25, abs=1e-9)


@pytest.mark.parametrize("incremental", [False, True])
def test_native_float_solver_factory_is_checked_after_construction(incremental):
    class FloatSolver(FakeIPSoft):
        supports_float_weights = True

        def add_soft_unit(self, lit, weight):
            self.soft_map[lit] = weight

        def get_cost(self):
            return sum(w for lit, w in self.soft_map.items() if lit < 0)

    def factory(**kwargs):
        return FloatSolver(**kwargs)

    m = Model()
    x = m.bool("x")
    m &= x
    m.obj.add(x, weight=0.375)
    result = m.solve(solver=factory, incremental=incremental)
    assert result.ok
    assert result.cost == 0.375


@pytest.mark.parametrize("backend", ["coretrail", "rc2"])
@pytest.mark.parametrize("incremental", [False, True])
def test_native_float_weights_choose_and_update_the_optimum(backend, incremental):
    from hermax.core.coretrail_py import CoreTrailSolver
    from hermax.core.rc2.rc2_reentrant import RC2Reentrant

    solver_class = CoreTrailSolver if backend == "coretrail" else RC2Reentrant
    m = Model()
    x, y = m.bool("x"), m.bool("y")
    m &= x | y
    m &= ~x | ~y
    tx = m.obj.add(x, weight=0.9)
    ty = m.obj.add(y, weight=0.1)

    def check(expected_x, expected_cost):
        result = m.solve(solver=solver_class, incremental=incremental)
        assert result.status == "optimum"
        assert result[x] is expected_x
        assert result[y] is (not expected_x)
        assert result.cost == pytest.approx(expected_cost, rel=1e-12, abs=1e-12)
        recomputed = tx.weight * int(result[x]) + ty.weight * int(result[y])
        assert result.cost == pytest.approx(recomputed, rel=1e-12, abs=1e-12)

    check(False, 0.1)
    m.obj.update(ty, weight=1.1)
    check(True, 0.9)
    m.obj.update(ty, weight=0)
    check(False, 0)
    m.obj.update(ty, weight=0.375)
    check(False, 0.375)


@pytest.mark.parametrize("backend", ["coretrail", "rc2"])
@pytest.mark.parametrize("incremental", [False, True])
def test_native_small_coefficients_survive_objective_replacement(backend, incremental):
    m = Model()
    a, b = m.bool("a"), m.bool("b")
    m &= a | b
    m &= ~a | ~b

    def check(expected_a, expected_cost):
        result = m.solve(maxsat_backend=backend, incremental=incremental)
        assert result.status == "optimum"
        assert (result[a], result[b]) == (expected_a, not expected_a)
        assert result.cost == pytest.approx(expected_cost, rel=1e-12, abs=0)

    m.obj.add(a, weight=2e-13)
    m.obj.add(b, weight=1e-13)
    check(False, 1e-13)

    m.obj.set(1e-13 * a + 2e-13 * b)
    check(True, 1e-13)

    # Combining duplicate terms can leave a small, meaningful residual.
    m.obj.set(a - (1.0 - 1e-13) * a + 2e-13 * b)
    check(True, 1.0 - (1.0 - 1e-13))

    # A negative coefficient requires a matching objective offset.
    m.obj.set(-1e-13 * a)
    check(True, -1e-13)


@pytest.mark.parametrize("constant", [-1, 1])
def test_native_small_weighted_constant_keeps_its_cost(constant):
    m = Model()
    m.obj.set(constant, weight=1e-13)
    result = m.solve()
    assert result.status == "optimum"
    assert result.cost == constant * 1e-13


def test_decimal_precision_quantizes_small_coefficients():
    m = Model()
    m.set_objective_precision(decimals=13)
    a = m.bool("a")
    m &= a
    m.obj.set(1e-13 * a)
    assert m.to_wcnf().wght == [1]
    assert m.solve().cost == 1e-13


def test_fractional_negated_threshold_objective():
    m = Model()
    m.set_objective_precision(decimals=2)
    x = m.int("x", 0, 33)
    m &= x == 17
    m.obj += sum(0.5 * (x < k) for k in range(1, 34))
    assert m.solve().cost == 8


def test_threshold_compression_uses_quantized_weights():
    m = Model()
    m.set_objective_precision(decimals=2)
    x = m.int("x", 0, 33)
    alternative = m.bool("alternative")
    m &= (x == 0).only_if(alternative)
    m &= (x == 6).only_if(~alternative)
    m.obj += sum(0.014 * (x >= k) for k in range(1, 34)) + 0.07 * alternative
    result = m.solve()
    assert result.status == "optimum"
    assert result[x] == 6
    assert result.cost == 0.06


def test_negative_objective_offset_matches_quantized_terms():
    m = Model()
    m.set_objective_precision(decimals=2)
    a, b = m.bool("a"), m.bool("b")
    m &= ~a
    m &= ~b
    m.obj += -0.014 * a - 0.014 * b
    assert m.solve().cost == 0


def test_decimal_precision_preserves_large_integer_weights():
    m = Model()
    m.set_objective_precision(decimals=0)
    a = m.bool("a")
    m.obj += (2**53 + 1) * a + 2**53 * ~a
    assert sorted(m.to_wcnf().wght) == [2**53, 2**53 + 1]
    m &= a
    assert m.solve().cost == 2**53 + 1


def test_reweighting_threshold_objective_uses_original_terms():
    m = Model()
    m.set_objective_precision(decimals=2)
    x = m.int("x", 0, 33)
    m &= x == 6
    handle = m.obj.add(sum(x >= k for k in range(1, 34)))
    assert m.solve().cost == 6
    m.obj.update(handle, weight=0.014)
    assert m.solve().cost == 0.06


@pytest.mark.parametrize("threshold", [None, 2])
def test_weighted_integer_objective_rounds_before_encoding(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    m.set_objective_precision(decimals=2)
    x = m.int("x", 0, 33)
    alternative = m.bool("alternative")
    m &= (x == 0).only_if(alternative)
    m &= (x == 6).only_if(~alternative)
    m.obj.add(2 * x, weight=0.007)
    m.obj += 0.07 * alternative
    result = m.solve()
    assert result.status == "optimum"
    assert result[x] == 6
    assert result.cost == 0.06

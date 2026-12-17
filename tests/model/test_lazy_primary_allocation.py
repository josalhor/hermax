"""The default compiler defers primary allocation until a compilation barrier."""

import pytest
from pysat.solvers import Solver

from hermax.model import Model
from hermax.model.expressions import Literal


def lazy_model(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    return m


@pytest.mark.parametrize("threshold", [None, 2])
def test_affine_intake_allocates_no_primary_bits(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -4, 8)
    y = m.int("y", -2, 6)
    assert m._top_id() == 0
    m &= x + y == 3
    m &= 2 * x - y >= 0
    assert m._top_id() == 0
    assert len(m._hard) == 0
    m.compile()
    assert not x._encoding_pending and not y._encoding_pending
    result = m.solve()
    assert result.ok
    assert result[x] + result[y] == 3
    assert 2 * result[x] - result[y] >= 0


@pytest.mark.parametrize("threshold", [None, 2])
def test_scalar_predicates_are_stable_and_exact(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -2, 3)
    ge = x >= 1
    eq = x == 0
    assert isinstance(ge, Literal) and isinstance(eq, Literal)
    assert (x > 0) is ge
    assert (x < 1) is ~ge
    assert (x <= 0) is ~ge
    assert (x == 0) is eq
    assert m._top_id() == 2
    assert x._encoding_pending
    values = [x == k for k in range(-2, 4)]
    cnf = m.to_cnf()
    assert (x >= 1) is ge
    assert (x == 0) is eq
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for k, indicator in zip(range(-2, 4), values):
            assert solver.solve(assumptions=[indicator.id])
            assert solver.solve(assumptions=[indicator.id, ge.id]) == (k >= 1)
            assert solver.solve(assumptions=[indicator.id, -ge.id]) == (k < 1)
            assert solver.solve(assumptions=[indicator.id, eq.id]) == (k == 0)
            assert solver.solve(assumptions=[indicator.id, -eq.id]) == (k != 0)


@pytest.mark.parametrize("threshold", [None, 2])
def test_scalar_hard_posting_waits_for_compile(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -5, 5)
    cut = x >= 0
    ne = x != 1
    m &= cut
    m &= ne
    m &= 2 * x <= 4
    assert x._encoding_pending
    assert m._top_id() == 2
    result = m.solve()
    assert result.ok and result[x] in (0, 2)
    assert (x.lb, x.ub) == (-5, 5)
    assert (x >= 0) is cut


@pytest.mark.parametrize("threshold", [None, 2])
def test_unused_integer_and_compilation_barrier(threshold):
    m = lazy_model(threshold)
    x = m.int("x", 3, 10)
    y = m.int("y", -2, 1)
    assert x._encoding_pending and y._encoding_pending
    m.compile()
    assert not x._encoding_pending and not y._encoding_pending
    z = m.int("z", 0, 4)
    assert z._encoding_pending
    result = m.solve()
    assert result.ok
    assert 3 <= result[x] <= 10
    assert -2 <= result[y] <= 1


@pytest.mark.parametrize("threshold", [None, 2])
def test_incremental_new_integer_after_solve(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -3, 3)
    m &= x == 2
    assert m.solve()[x] == 2
    y = m.int("y", 0, 5)
    p = y >= 3
    m &= x + y == 6
    m &= p
    assert y._encoding_pending
    result = m.solve()
    assert result.ok and result[y] == 4
    assert result[x] == 2


@pytest.mark.parametrize("eager", [False, True])
def test_single_compiler_with_two_schedules(eager):
    m = Model()
    m.set_integer_binary_threshold(None)
    m.set_eager_compilation(eager)
    x = m.int("x", 0, 100)
    assert x._encoding_pending is (not eager)
    assert m._top_id() == (100 if eager else 0)
    m &= x >= 5
    assert x._encoding_pending is (not eager)
    m &= x <= 8
    assert m.solve()[x] in range(5, 9)
    assert not hasattr(m, "set_static_arithmetic")


@pytest.mark.parametrize("threshold", [None, 64])
def test_compresses_affine_domains_before_allocating(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = m.int("y", -1000, 1000)
    m &= x >= 10
    m &= x <= 12
    m &= y + x == 20
    assert m._top_id() == 2
    m.compile()
    assert (x.lb, x.ub) == (-1000, 1000)
    assert (y.lb, y.ub) == (-1000, 1000)
    assert (x._compact_owner.lb, x._compact_owner.ub) == (10, 12)
    assert (y._compact_owner.lb, y._compact_owner.ub) == (8, 10)
    assert x._compact_owner is not None and y._compact_owner is not None
    assert m._top_id() < 30
    result = m.solve()
    assert result.ok and 10 <= result[x] <= 12
    assert result[x] + result[y] == 20


@pytest.mark.parametrize("threshold", [None, 2])
def test_compact_fixed_value_and_later_predicates(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -100, 100)
    p = x == 7
    m &= p
    m.compile()
    assert x._compact_owner.lb == x._compact_owner.ub == 7
    assert x._compact_owner is not None
    assert (x == 7) is p
    assert m.solve()[x] == 7
    q = x == 6
    m &= q
    assert not m.solve().ok


@pytest.mark.parametrize("threshold", [None, 2])
def test_compact_offset_alias_shares_physical_bits(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -5, 9)
    m &= x >= 2
    m &= x <= 4
    m.compile()
    assert x._compact_owner is not None
    top = m._top_id()
    from hermax.model.variables import IntVar

    view = IntVar._from_offset(x, 10, "shifted")
    assert (view.lb, view.ub) == (5, 19)
    assert m._top_id() == top
    m &= view == 13
    r = m.solve()
    assert r.ok and r[x] == 3 and r[view] == 13
    assert not x._stored_threshold_lits
    assert x._stored_binary_view is None


@pytest.mark.parametrize("threshold", [None, 2])
def test_legacy_observation_pins_original_encoding(threshold):
    m = lazy_model(threshold)
    x = m.int("x", 0, 9)
    # Force native representation before a narrowing fact is available.
    with m.physical_inspection():
        if x._binary_primary:
            bits = x._binary_view
        else:
            bits = x._threshold_lits
    m &= x == 2
    m.compile()
    assert x._compact_owner is None
    assert m.solve()[x] == 2


@pytest.mark.parametrize("threshold", [None, 64])
def test_distinct_and_order_use_compact_domains_in_same_batch(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", -1000, 1000), m.int("y", -1000, 1000)
    m &= m.vector([x, y]).all_different()
    m &= m.increasing([x, y])
    m &= x >= 5
    m &= y <= 7
    m &= x + y == 12
    assert x._encoding_pending and y._encoding_pending
    m.compile()
    assert x._compact_owner is not None and y._compact_owner is not None
    assert m._top_id() < 40
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (5, 7)


@pytest.mark.parametrize("threshold", [None, 64])
def test_sum_var_stays_symbolic(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = m.int("y", -1000, 1000)
    z = m.sum_var([x, y])
    m &= x == 3
    m &= y == -2
    assert z._encoding_pending
    m.compile()
    assert z._compact_owner.lb == z._compact_owner.ub == 1
    assert m.solve()[z] == 1


@pytest.mark.parametrize("threshold", [None, 64])
def test_compact_element_preserves_array_origin(threshold):
    m = lazy_model(threshold)
    index = m.int("index", 5, 9)
    target = m.int("target", 0, 100)
    m &= ([10, 20, 30, 40, 50] @ index) == target
    m &= index == 7
    m.compile()
    result = m.solve()
    assert result.ok and result[target] == 30
    assert index._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_integer_table_waits_for_arithmetic(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", 0, 1000), m.int("y", 0, 1000)
    m &= m.table([x, y], allowed=[(1, 2), (3, 4)])
    m &= x + y == 7
    m &= x >= 3
    m &= y <= 4
    assert x._encoding_pending and y._encoding_pending
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (3, 4)
    assert x._compact_owner is not None and y._compact_owner is not None


def test_product_initializes_storage_before_native_allocation():
    m = Model()
    x, y = m.int("x", 0, 4), m.int("y", 0, 4)
    z = m.product(x, y)
    m &= x == 2
    m &= y == 3
    m &= z + x == 8
    result = m.solve()
    assert result.ok and result[z] == 6


@pytest.mark.parametrize("threshold", [None, 64])
def test_numeric_objective_compiles_after_domain_selection(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    term = m.obj.add(2 * x + 1, weight=3)
    m.obj.update(term, weight=4)
    assert x._encoding_pending
    assert not m._soft_store.rows
    m &= x >= 3
    m &= x <= 5
    result = m.solve()
    assert result.ok and result[x] == 3 and result.cost == 28
    assert x._compact_owner is not None
    m.obj.update(term, weight=2)
    assert m.solve().cost == 14


def test_pending_objective_replace_clear_and_exclusivity():
    m = lazy_model(None)
    x = m.int("x", 0, 100)
    stale = m.obj.add(x)
    with pytest.raises(ValueError):
        m.tier_obj.add(x)
    m.obj = 2 * x
    with pytest.raises(ValueError):
        m.obj.update(stale, weight=2)
    m.obj.clear()
    m.tier_obj.add(x, tier=0)
    with pytest.raises(ValueError):
        m.obj.add(x)
    m.tier_obj.clear()
    m &= x == 3
    assert m.solve()[x] == 3
    assert not m._soft_store.rows


def test_pending_lexicographic_objective():
    m = lazy_model(64)
    x, y = m.int("x", 0, 1000), m.int("y", 0, 1000)
    m.tier_obj.set_lexicographic(x, y)
    assert x._encoding_pending and y._encoding_pending
    m &= x + y == 7
    m &= x >= 2
    m &= y <= 4
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (3, 4)
    assert x._compact_owner is not None and y._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_derived_affine_operations_wait_for_bounds(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    q = m.floor_div(x, 3)
    r = m.modulo(x, 3)
    scaled = m.scale(x, -2)
    assert all(v._encoding_pending for v in (x, q, r, scaled))
    m &= x == -8
    result = m.solve()
    assert result.ok
    assert (result[q], result[r], result[scaled]) == (-3, 1, 16)
    assert all(v._compact_owner is not None for v in (x, q, r, scaled))


@pytest.mark.parametrize("value", [-8, 0, 8])
def test_symbolic_truncating_division_and_remainder(value):
    m = lazy_model(64)
    x = m.int("x", -1000, 1000)
    q = m.trunc_div(x, -3)
    r = m.trunc_mod(x, 3)
    assert x._encoding_pending
    m &= x == value
    result = m.solve()
    assert result.ok
    expected = int(value / -3)
    assert result[q] == expected
    assert result[r] == value + 3 * expected


@pytest.mark.parametrize("threshold", [None, 64])
def test_scheduling_globals_wait_for_compact_windows(threshold):
    m = lazy_model(threshold)
    a, b = m.int("a", 0, 1000), m.int("b", 0, 1000)
    m &= m.no_overlap([a, b], [2, 2])
    m &= a == 5
    m &= b >= 5
    m &= b <= 7
    assert a._encoding_pending and b._encoding_pending
    result = m.solve()
    assert result.ok and (result[a], result[b]) == (5, 7)
    assert a._compact_owner is not None and b._compact_owner is not None
    assert m._top_id() < 60


@pytest.mark.parametrize("threshold", [None, 64])
def test_reified_global_uses_compact_values(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", 0, 1000), m.int("y", 0, 1000)
    flag = m.bool("equal")
    m &= m.all_equal([x, y]).iff(flag)
    m &= x == 4
    m &= y == 5
    assert x._encoding_pending and y._encoding_pending
    result = m.solve()
    assert result.ok and not result[flag]
    assert x._compact_owner is not None and y._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_regular_waits_for_domain_selection(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", 0, 1000), m.int("y", 0, 1000)
    m &= m.regular([x, y], [(0, 3, 1), (1, 4, 2)], 0, [2])
    m &= x >= 2
    m &= x <= 4
    m &= y >= 3
    m &= y <= 5
    assert x._encoding_pending and y._encoding_pending
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (3, 4)
    assert x._compact_owner is not None and y._compact_owner is not None


def test_prepare_selects_maxsat_after_pending_objective():
    m = lazy_model(64)
    x = m.int("x", 0, 1000)
    m.obj.add(x)
    m &= x >= 3
    m &= x <= 5
    m.prepare()
    assert m._inc_state.mode == "maxsat"
    assert m.solve()[x] == 3
    m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 64])
def test_offset_alias_before_preprocessing(threshold):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = IntVar._from_offset(x, 10, "shifted")
    m &= y + x == 24
    assert x._encoding_pending and m._top_id() == 0
    m.compile()
    assert x._compact_owner is not None
    assert x._compact_owner.lb == x._compact_owner.ub == 7
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (7, 17)
    assert m._top_id() < 10


@pytest.mark.parametrize("threshold", [None, 64])
def test_opaque_guard_does_not_pin_before_hard_bounds(threshold):
    m = lazy_model(threshold)
    x = m.int("x", 0, 1000)
    flag = m.bool("flag")
    m &= (x == 7) | flag
    m &= x >= 5
    m &= x <= 8
    assert x._encoding_pending
    m &= ~flag
    result = m.solve()
    assert result.ok and result[x] == 7
    assert x._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_opaque_derived_comparison_does_not_pin(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = m.int("y", 0, 100)
    m &= x // 3 + y == 10
    m &= x == -8
    assert x._encoding_pending
    result = m.solve()
    assert result.ok and result[y] == 13
    assert x._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_symbolic_mask_and_square(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    flag = m.bool("flag")
    masked = m.product(flag, x)
    square = m.product(x, x)
    m &= x == -7
    m &= flag
    assert x._encoding_pending
    result = m.solve()
    assert result.ok and result[masked] == -7 and result[square] == 49
    assert x._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_set_membership_of_symbolic_offset(threshold):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = IntVar._from_offset(x, 10, "shifted")
    selected = m.int_set("selected", values=[12, 13, 14])
    member = selected.contains(y)
    m &= member
    m &= selected.contains(13)
    m &= x == 3
    assert x._encoding_pending
    result = m.solve()
    assert result.ok and result[y] == 13 and result[member]
    assert x._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 64])
def test_count_equal_does_not_observe_offset_bits(threshold):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    y = IntVar._from_offset(x, 10, "shifted")
    m &= m.count_equal([12, 13, 13, 14], y) == 2
    m &= x >= 2
    m &= x <= 4
    assert x._encoding_pending
    result = m.solve()
    assert result.ok and result[x] == 3
    assert x._compact_owner is not None


def test_invalid_opaque_pb_rejected_on_posting():
    m = Model()
    x = m.int("x", 0, 10)
    flag = m.bool("flag")
    with pytest.raises(ValueError, match="integer coefficients"):
        m &= x + 0.5 * flag <= 5


@pytest.mark.parametrize("threshold", [None, 64])
def test_guarded_increasing_does_not_narrow_unconditionally(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", -100, 100), m.int("y", -100, 100)
    flag = m.bool("flag")
    m &= m.increasing([x, y]).only_if(flag)
    m &= x == 3
    m &= y == 1
    m &= ~flag
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (3, 1)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("eager", [False, True])
def test_schedules_have_identical_projected_solutions(threshold, eager):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    m.set_eager_compilation(eager)
    x, y = m.int("x", -2, 4), m.int("y", 0, 4)
    flags = [(x == i, y == j, i, j) for i in range(-2, 5) for j in range(5)]
    m &= x + y == 3
    m &= m.increasing([x, y])
    m &= x != 0
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for a, b, i, j in flags:
            expected = i + j == 3 and i <= j and i != 0
            assert solver.solve(assumptions=[m._lit_to_dimacs(a), m._lit_to_dimacs(b)]) is expected


def test_switch_to_eager_commits_existing_batch_before_new_declarations():
    m = lazy_model(None)
    x = m.int("x", -1000, 1000)
    m &= x >= 5
    m &= x <= 7
    m.set_eager_compilation(True)
    assert (x._compact_owner.lb, x._compact_owner.ub) == (5, 7)
    before = m._top_id()
    y = m.int("y", 0, 4)
    assert not y._encoding_pending
    assert m._top_id() == before + 4
    m &= x + y == 7
    m.set_eager_compilation(False)
    z = m.int("z", 0, 10)
    assert z._encoding_pending
    m &= z == 2
    result = m.solve()
    assert result.ok and result[x] + result[y] == 7 and result[z] == 2


@pytest.mark.parametrize("threshold", [None, 64])
@pytest.mark.parametrize("bound,expected", [(10, True), (-10, False)])
def test_product_constant_cut_after_compression(threshold, bound, expected):
    m = lazy_model(threshold)
    x, y = m.int("x", -100, 100), m.int("y", -100, 100)
    product = m.product(x, y)
    cut = product <= bound
    m &= x == 2
    m &= y == 3
    assert x._encoding_pending and y._encoding_pending
    assert m.solve(assumptions=[cut if expected else ~cut]).ok
    assert not m.solve(assumptions=[~cut if expected else cut]).ok


def test_repeated_symbolic_nonlinear_operands_reuse_definitions():
    m = lazy_model(64)
    x, y = m.int("x", -1000, 1000), m.int("y", -1000, 1000)
    p = m.product(x + 1, y - 2)
    assert m.product(y - 2, x + 1) is p
    a = m.abs(x - y)
    assert m.abs(y - x) is a
    assert x._encoding_pending and y._encoding_pending and a._encoding_pending
    m &= x == 3
    m &= y == 5
    result = m.solve()
    assert result.ok and result[p] == 12 and result[a] == 2


def test_partial_element_value_waits_for_domain_selection():
    m = lazy_model(None)
    index = m.int("index", 0, 2)
    value = m.element([100, 200, 300], index).value
    assert index._encoding_pending and value._encoding_pending
    m &= index == 1
    m &= value == 200
    result = m.solve()
    assert result.ok and result[value] == 200


def test_power_definition_respects_narrowed_result():
    m = lazy_model(64)
    x = m.int("x", -10, 10)
    p = m.power(x, 3)._realize()
    assert x._encoding_pending and p._encoding_pending
    m &= x >= 2
    m &= x <= 4
    m &= p == 27
    result = m.solve()
    assert result.ok and result[x] == 3 and result[p] == 27
    assert not m.solve(assumptions=[x == 2]).ok


@pytest.mark.parametrize("threshold", [None, 2])
def test_absolute_upper_bound_participates_in_primary_selection(threshold):
    m = lazy_model(threshold)
    x = m.int("x", -1000, 1000)
    m &= abs(x) <= 3
    assert x._encoding_pending
    m.compile()
    assert (x._compact_owner.lb, x._compact_owner.ub) == (-3, 3)
    assert m.solve().ok
    assert not m.solve(assumptions=[x == 4]).ok


@pytest.mark.parametrize("coefficient", [-3, 1, 4])
def test_signed_binary_objective_export_exact_cost(coefficient):
    # Independent of the native MaxSAT backend and its time-limit handling.
    from pysat.examples.rc2 import RC2

    m = lazy_model(2)
    x = m.int("x", -5, 7)
    m.obj += coefficient * x
    assert x._encoding_pending
    formula = m.to_wcnf()
    with RC2(formula.to_pysat()) as solver:
        raw = solver.compute()
        assert raw is not None
        expected = 7 if coefficient < 0 else -5
        assert m.decode_model(raw)[x] == expected
        assert solver.cost + m._objective_constant == coefficient * expected


@pytest.mark.parametrize("threshold", [None, 64])
def test_product_many_cuts_do_not_force_primary_allocation(threshold):
    m = lazy_model(threshold)
    x, y = m.int("x", 0, 20), m.int("y", 0, 20)
    p = m.product(x, y)
    cuts = [p <= k for k in range(2, 10)]
    assert not p._ready
    assert x._encoding_pending and y._encoding_pending
    assert m._top_id() == len(cuts)
    m &= x == 2
    m &= y == 3
    for k, cut in zip(range(2, 10), cuts):
        result = m.solve(assumptions=[cut if 6 <= k else ~cut])
        assert result.ok and result[p] == 6
        assert not m.solve(assumptions=[~cut if 6 <= k else cut]).ok
    assert not p._ready


def test_new_deferred_definition_after_compile_is_not_realized_by_posting():
    m = Model()
    x = m.int("x", 0, 100)
    m &= x >= 2
    m &= x <= 4
    m.compile()
    cut = x == 3
    assert cut.id not in m._realized_literal_defs
    before = len(m._hard)
    m &= cut
    assert cut.id not in m._realized_literal_defs
    assert len(m._hard) == before
    assert m.solve()[x] == 3


@pytest.mark.parametrize(
    "kind",
    ["affine", "table", "distinct", "cumulative", "product", "soft_pb", "soft_global", "tier_soft"],
)
def test_public_intake_never_allocates_primary_bits(monkeypatch, kind):
    from hermax.model.variables import IntVar

    m = lazy_model(None)

    def unexpected(*args, **kwargs):
        raise AssertionError("primary bits allocated before compilation")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        x, y = m.int("x", 0, 100), m.int("y", 0, 100)
        if kind == "affine":
            m &= x + y == 5
        elif kind == "table":
            m &= m.table([x, y], allowed=[(2, 3)])
        elif kind == "distinct":
            m &= m.vector([x, y]).all_different()
        elif kind == "cumulative":
            m &= m.cumulative([x, y], [1, 1], [1, 1], 1)
        elif kind == "product":
            p = m.product(x, y)
            for k in range(6, 12):
                m &= p <= k
        elif kind == "soft_pb":
            with pytest.warns(FutureWarning):
                ref = m.obj.add_soft(2 * x + y <= 6, 3)
            m.obj.update(ref, weight=4)
        elif kind == "soft_global":
            with pytest.warns(FutureWarning):
                m.obj.add_soft(m.all_equal([x, y]), 4)
        elif kind == "tier_soft":
            with pytest.warns(FutureWarning):
                m.tier_obj.add_soft(x + y <= 4, weight=4, tier=0)
        m &= x == 2
        m &= y == 3
        assert x._encoding_pending and y._encoding_pending
    result = m.solve()
    assert result.ok and (result[x], result[y]) == (2, 3)
    assert x._compact_owner is not None and y._compact_owner is not None
    if kind in ("soft_pb", "soft_global"):
        assert result.cost == 4


@pytest.mark.parametrize("threshold", [None, 2])
def test_readiness_observation_does_not_pin_offset_owner(threshold):
    from hermax.model.integer.views import binary_view_ready

    m = lazy_model(threshold)
    task = m.interval("job", start=-1000, duration=5, end=1005)
    assert not binary_view_ready(task.start)
    assert not binary_view_ready(task.end)
    assert task.start._encoding_pending and m._top_id() == 0
    m &= task.start >= 3
    m &= task.end <= 10
    m.compile()
    assert task.start._compact_owner is not None
    assert (task.start._compact_owner.lb, task.start._compact_owner.ub) == (3, 5)
    result = m.solve()
    assert result.ok and result[task.end] == result[task.start] + 5


def test_explicit_offset_view_observation_shares_uncompressed_bits():
    m = lazy_model(None)
    task = m.interval("job", start=0, duration=3, end=10)
    with m.physical_inspection():
        bits = task.end._get_binary_view()
    assert bits is task.start._get_binary_view()
    assert task.end._threshold_lits is task.start._threshold_lits


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("op", ["eq", "ne", "le", "lt", "ge", "gt"])
def test_product_integer_comparison_stays_symbolic(monkeypatch, reverse, op):
    import operator
    from hermax.model.variables import IntVar

    m = lazy_model(None)
    x, y = m.int("x", -20, 20), m.int("y", 0, 20)
    z = m.int("z", -400, 400)
    p = m.product(x, y)
    compare = getattr(operator, op)

    def unexpected(*args, **kwargs):
        raise AssertionError("product relation allocated before compilation")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        flag = m.bool()
        relation = compare(z, p) if reverse else compare(p, z)
        m &= relation.iff(flag)
        m &= x == -2
        m &= y == 3
        m &= z == -5
        assert not p._ready
        assert all(v._encoding_pending for v in (x, y, z))

    expected = compare(-5, -6) if reverse else compare(-6, -5)
    result = m.solve(assumptions=[flag if expected else ~flag])
    assert result.ok and result[p] == -6 and result[z] == -5
    assert not m.solve(assumptions=[~flag if expected else flag]).ok


@pytest.mark.parametrize("operation", ["range", "forbid", "named_range", "named_forbid"])
def test_product_value_predicates_do_not_pin_encoding(monkeypatch, operation):
    from hermax.model.variables import IntVar

    m = lazy_model(None)
    x, y = m.int("x", -100, 100), m.int("y", 0, 100)
    p = m.product(x, y)
    target = m.product(x, y, name="named") if operation.startswith("named") else p

    def unexpected(*args, **kwargs):
        raise AssertionError("product value predicate allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        flag = m.bool()
        if operation.endswith("range"):
            condition = target.in_range(-7, -5)
            assert target.in_range(-7, -5) is condition
        else:
            condition = target.forbid_value(-6)
        m &= condition.iff(flag)
        m &= x == -2
        m &= y == 3
        assert not p._ready
        assert x._encoding_pending and y._encoding_pending

    expected = operation.endswith("range")
    result = m.solve(assumptions=[flag if expected else ~flag])
    assert result.ok and result[target] == -6
    assert not m.solve(assumptions=[~flag if expected else flag]).ok
    assert not p._ready


@pytest.mark.parametrize("reified", [False, True])
def test_new_derived_expression_after_compile_remains_deferred(monkeypatch, reified):
    from hermax.model.variables import IntVar

    m = lazy_model(None)
    x = m.int("x", -10, 10)
    m.compile()
    q = x // 3
    flag = m.bool()
    before = m._top_id(), len(m._hard)

    def unexpected(*args, **kwargs):
        raise AssertionError("derived integer allocated before compilation")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        condition = q == 2
        m &= condition.iff(flag) if reified else condition
        assert q._realized is None
        assert (m._top_id(), len(m._hard)) == before

    for value in (5, 6, 8, 9):
        fixed = [x == value]
        if reified:
            expected = value // 3 == 2
            result = m.solve(assumptions=[*fixed, flag if expected else ~flag])
            assert result.ok
            assert not m.solve(assumptions=[*fixed, ~flag if expected else flag]).ok
        else:
            assert m.solve(assumptions=fixed).ok is (value // 3 == 2)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("conjunction", [False, True])
def test_tier_soft_clauses_do_not_pin_primary_encodings(monkeypatch, threshold, conjunction):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x, y = m.int("x", 0, 100), m.int("y", 0, 100)

    def unexpected(*args, **kwargs):
        raise AssertionError("tiered soft clause allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        a, b = x >= 5, y >= 5
        condition = (a & b) if conjunction else (a | b)
        with pytest.warns(FutureWarning):
            m.tier_obj.add_soft(condition, weight=4, tier=0)
        m &= x == 2
        m &= y == 6
        assert x._encoding_pending and y._encoding_pending

    result = m.solve()
    assert result.ok and (result[x], result[y]) == (2, 6)
    assert result.tier_costs == [4 if conjunction else 0]
    assert x._compact_owner is not None and y._compact_owner is not None


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("kind", ["min", "max"])
def test_product_extrema_comparison_stays_symbolic(monkeypatch, threshold, kind):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x, y = m.int("x", 0, 10), m.int("y", 0, 10)
    z = m.int("z", 0, 100)
    p = m.product(x, y)

    def unexpected(*args, **kwargs):
        raise AssertionError("product extrema allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        condition = getattr(m.vector([p, z]), kind)() <= 6
        assert not p._ready
        m &= condition
        m &= x == 2
        m &= y == 3
        m &= z == 7
        assert not p._ready
        assert all(v._encoding_pending for v in (x, y, z))

    result = m.solve()
    if kind == "min":
        assert result.ok and result[p] == 6 and result[z] == 7
    else:
        assert result.status == "unsat"


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("mode", ["hard", "guarded", "flat_soft", "tier_soft"])
def test_composed_derived_relation_after_compile_stays_deferred(monkeypatch, threshold, mode):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x = m.int("x", 0, 10)
    m.compile()
    flag, gate = m.bool(), m.bool()
    q = x // 3

    def unexpected(*args, **kwargs):
        raise AssertionError("composed relation allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        condition = (q == 2).iff(flag) & flag
        if mode == "hard":
            m &= condition
        elif mode == "guarded":
            m &= condition.only_if(gate)
            m &= gate
        else:
            objective = m.obj if mode == "flat_soft" else m.tier_obj
            with pytest.warns(FutureWarning):
                objective.add_soft(condition, weight=4)
        assert q._realized is None

    for value in (5, 6, 8, 9):
        result = m.solve(assumptions=[x == value])
        expected = value // 3 == 2
        if mode in ("hard", "guarded"):
            assert result.ok is expected
            if not expected:
                assert result.status == "unsat"
        else:
            assert result.ok
            assert result.cost == (0 if expected else 4)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("operation", ["scale", "floor_div"])
def test_product_identity_alias_stays_symbolic(monkeypatch, threshold, operation):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    x, y = m.int("x", -10, 10), m.int("y", 0, 10)
    p = m.product(x, y)

    def unexpected(*args, **kwargs):
        raise AssertionError("product alias allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        alias = getattr(m, operation)(p, 1, name="alias")
        m &= alias == -6
        m &= x == -2
        m &= y == 3
        assert not p._ready
        assert x._encoding_pending and y._encoding_pending

    result = m.solve()
    assert result.ok and result[alias] == result[p] == -6


@pytest.mark.parametrize("threshold", [None, 2])
def test_nvalue_derived_definition_waits_for_compile(monkeypatch, threshold):
    from hermax.model.variables import IntVar

    m = lazy_model(threshold)
    xs = m.int_vector("x", 3, 0, 10)
    n = m.nvalue(xs)

    def unexpected(*args, **kwargs):
        raise AssertionError("distinct count allocated primary bits")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        z = m.scale(n, 2)
        assert n._realized._encoding_pending
        assert z._encoding_pending
        for x, value in zip(xs, (1, 1, 2)):
            m &= x == value

    result = m.solve()
    assert result.ok and result[z] == 4


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("tiered", [False, True])
def test_derived_objective_definitions_are_presolved(threshold, tiered):
    m = lazy_model(threshold)
    x = m.int("x", 0, 1000)
    q = x // 3
    objective = m.tier_obj if tiered else m.obj
    objective.add(q)
    m &= x == 6
    m.compile()
    owner = q._realized._compact_owner
    assert owner is not None and (owner.lb, owner.ub) == (2, 2)
    result = m.solve()
    assert result.ok and result.cost == 2


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("precompiled", [False, True])
def test_long_named_alias_chains_are_flat_and_incremental(threshold, precompiled):
    from hermax.model.variables import IntVar

    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("root", -2, 4)
    if precompiled:
        m &= x >= 0
        m.prepare()
    current = x
    aliases = []
    for i in range(1500):
        current = m.scale(current, 1, name=f"alias{i}")
        aliases.append(current)
    shifted = current
    for i in range(1500):
        shifted = IntVar._from_offset(shifted, 1 if i % 2 == 0 else -1, f"shift{i}")
    assert (shifted.lb, shifted.ub) == (x.lb, x.ub)
    m &= shifted >= 1
    try:
        r = m.solve(assumptions=[current == 3])
        assert r.ok and all(r[a] == 3 for a in (x, shifted, *aliases[::100]))
        assert not m.solve(assumptions=[x == 0]).ok
        assert m.solve(assumptions=[shifted == 2]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("compact", [False, True])
def test_exact_value_dims_match_literal_patterns(threshold, compact):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x = m.int("x", -3, 5)
    p = [x == k for k in range(-3, 6)]
    if compact:
        m &= x >= -1
        m &= x <= 3
    m.compile()
    for k in range(-3, 6):
        assert x._exact_value_dims(k) == tuple(m._lit_to_dimacs(a) for a in x._exact_value_atoms(k))
    for k, lit in zip(range(-3, 6), p):
        r = m.solve(assumptions=[lit])
        assert r.ok == (not compact or -1 <= k <= 3)
        if r.ok:
            assert r[x] == k
    m.close_incremental()


def test_order_predicate_lowering_does_not_instantiate_threshold_wrappers():
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", 0, 50)
    predicates = [x == v for v in range(51)]
    m.compile()
    assert not x._threshold_lits._cache
    assert m.solve(assumptions=[predicates[31]])[x] == 31
    m.close_incremental()

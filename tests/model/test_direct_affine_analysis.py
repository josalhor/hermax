import random
from itertools import product

import pytest

from hermax.model import Model
from hermax.model.compilation.encoders import (
    _EncoderDispatch,
    _affine_pb_cache_key,
    _canonical_pb_cache_key,
)
from hermax.model.expressions import PBExpr
from hermax.model.integer.affine import semantic_affine_pair


def _expand(key):
    comparator, bound, runs = key
    pairs = tuple(
        (lit, row[1])
        for row in runs
        for lit in range(row[0], row[0] + (row[2] if len(row) == 3 else 1))
    )
    return comparator, bound, pairs


def test_compressed_cache_key_preserves_sorted_literal_multiset():
    rng = random.Random(670055)
    for _ in range(3000):
        lits = [rng.choice((-1, 1)) * rng.randint(1, 20) for _ in range(rng.randint(0, 40))]
        weights = [rng.randint(1, 3) for _ in lits]
        cmp = rng.choice(("<=", ">=", "=="))
        k = rng.randint(-10, 40)
        assert _expand(_canonical_pb_cache_key(cmp, k, lits, weights)) == (
            cmp,
            k,
            tuple(sorted(zip(lits, weights))),
        )


@pytest.mark.parametrize("op", ["<=", "<", ">=", ">", "=="])
def test_semantic_key_matches_lowered_key_with_offset_views(op):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -7, 4)
    y = m.int("y", 2, 9)
    z = m.int("z", -2, 2)
    from hermax.model.variables import IntVar

    v = IntVar._from_offset(x, 12, "view")
    lhs = 3 * v - 2 * y + 7
    rhs = -3 * z + 8
    affine = semantic_affine_pair(lhs, rhs)
    with m.physical_inspection():
        a = _affine_pb_cache_key(affine, op)
        n = _EncoderDispatch.normalize_comparison(m._lower_hard_pb(lhs), op, m._lower_hard_pb(rhs))
    b = _canonical_pb_cache_key(
        n.comparator, n.bound, [m._lit_to_dimacs(l) for l in n.literals], n.weights
    )
    assert a == b


def test_semantic_and_raw_forms_share_compilation_cache():
    m = Model()
    m.set_integer_binary_threshold(None)
    xs = [m.int("x" + str(i), -3, 5) for i in range(4)]
    lhs = sum((i + 1) * x for i, x in enumerate(xs))
    a = (lhs <= 6).clauses()
    before = m._top_id()
    with m.physical_inspection():
        b = (m._lower_hard_pb(lhs) <= 6).clauses()
    assert list(a.iter_enforcement_dimacs()) == list(b.iter_enforcement_dimacs())
    assert m._top_id() == before
    assert len(m._pb_clause_cache) == 1


@pytest.mark.parametrize("reified", [False, True])
def test_wide_affine_cut_does_not_expand_order_ladder(reified):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -5000, 5000)
    if reified:
        flag = m.bool()
        m &= (2 * x <= 14).iff(flag)
    else:
        m &= 2 * x <= 14
    assert x._encoding_pending
    assert list(m.to_cnf().clauses)[-1][-1] != 0
    assert len(x._physical_integer()._threshold_lits._cache) <= 1
    if not reified:
        assert x._physical_integer().ub == 7


@pytest.mark.parametrize("op", ["<=", "<", ">=", ">", "=="])
def test_mixed_semantic_key_matches_lowered_key(op):
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y = m.int("x", -7, 4), m.int("y", 2, 9)
    a, b = m.bool("a"), m.bool("b")
    lhs = 3 * x - 2 * a + 4 * (~a) + b
    rhs = 2 * y + a - 3 * b + 8
    affine = semantic_affine_pair(lhs, rhs)
    with m.physical_inspection():
        key = _affine_pb_cache_key(affine, op)
        n = _EncoderDispatch.normalize_comparison(m._lower_hard_pb(lhs), op, m._lower_hard_pb(rhs))
    assert key == _canonical_pb_cache_key(
        n.comparator, n.bound, [m._lit_to_dimacs(l) for l in n.literals], n.weights
    )


@pytest.mark.parametrize("reified", [False, True])
def test_wide_mixed_affine_cut_does_not_expand_order_ladder(reified):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -5000, 5000)
    b = m.bool("b")
    c = 2 * x + 5 * b <= 14
    if reified:
        m &= c.iff(m.bool("flag"))
    else:
        m &= c
    assert x._encoding_pending
    m.to_cnf()
    assert len(x._physical_integer()._threshold_lits._cache) <= 2
    if not reified:
        assert x._physical_integer().ub == 7


def test_semantic_amo_fact_uses_same_scaled_bound():
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", 0, 10)
    a, b, c = [m.bool(k) for k in ("a", "b", "c")]
    m &= 2 * x + 2 * a + 2 * b <= 3
    m.compile()
    assert tuple(sorted((a.id, b.id))) in m._known_amo_groups
    assert not m._known_eo_groups
    m &= 3 * a + 5 * b + 2 * c <= 6
    m &= a
    m &= b
    assert m.solve(backend="sat").status == "unsat"


def test_zero_weight_does_not_hide_integer_from_unit_sum_route():
    def compile_case(lowered):
        m = Model()
        m.set_integer_binary_threshold(None)
        x = m.int("x", 3, 7)
        a, b, c = [m.bool(k) for k in ("a", "b", "c")]
        rhs = x + 0 * a + 0 * b + 0 * (~c) - 5
        if lowered:
            with m.physical_inspection():
                rhs = m._lower_hard_pb(rhs)
        group = (a + b + c <= rhs).clauses()
        return list(group.iter_enforcement_dimacs()), m._top_id()

    assert compile_case(False) == compile_case(True)

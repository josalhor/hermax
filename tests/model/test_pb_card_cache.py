from __future__ import annotations

import pytest

from hermax.model import Model
import hermax.model as model_mod
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
import hermax.encoder.pbamo as pbamo_mod
from hermax.encoder._packed import PBEnc as PackedPBEnc, CardEnc as PackedCardEnc
from hermax.encoder._packed import _ModelPBAMOEnc as PBAMOEnc


def _count_calls(monkeypatch):
    calls = {
        "structured_auto_leq": 0,
        "structured_auto_eq": 0,
        "card_atmost": 0,
        "card_atleast": 0,
        "card_equals": 0,
        "amo": 0,
        "pb_leq": 0,
        "pb_geq": 0,
        "pb_equals": 0,
    }

    orig_auto_leq = PBAMOEnc._auto_leq_prepared
    orig_auto_eq = getattr(PBAMOEnc, "_auto_eq_prepared", None)
    orig_atmost = CardEnc.atmost
    orig_atleast = CardEnc.atleast
    orig_ceq = CardEnc.equals
    orig_leq = PBEnc.leq
    orig_geq = PBEnc.geq
    orig_peq = PBEnc.equals
    orig_amo = pbamo_mod._append_amo

    def amo(*args, **kwargs):
        calls["amo"] += 1
        return orig_amo(*args, **kwargs)

    def auto_leq(*args, **kwargs):
        calls["structured_auto_leq"] += 1
        return orig_auto_leq(*args, **kwargs)

    def auto_eq(*args, **kwargs):
        calls["structured_auto_eq"] += 1
        if orig_auto_eq is None:
            raise NotImplementedError("PBAMOEnc.auto_eq is not implemented")
        return orig_auto_eq(*args, **kwargs)

    def atmost(*args, **kwargs):
        calls["card_atmost"] += 1
        return orig_atmost(*args, **kwargs)

    def atleast(*args, **kwargs):
        calls["card_atleast"] += 1
        return orig_atleast(*args, **kwargs)

    def ceq(*args, **kwargs):
        calls["card_equals"] += 1
        return orig_ceq(*args, **kwargs)

    def leq(*args, **kwargs):
        calls["pb_leq"] += 1
        return orig_leq(*args, **kwargs)

    def geq(*args, **kwargs):
        calls["pb_geq"] += 1
        return orig_geq(*args, **kwargs)

    def peq(*args, **kwargs):
        calls["pb_equals"] += 1
        return orig_peq(*args, **kwargs)

    monkeypatch.setattr(PBAMOEnc, "_auto_leq_prepared", staticmethod(auto_leq))
    monkeypatch.setattr(PBAMOEnc, "_auto_eq_prepared", staticmethod(auto_eq), raising=False)
    monkeypatch.setattr(pbamo_mod, "_append_amo", amo)
    original_card_prepared = PackedCardEnc.encode_prepared

    def card_prepared(lits, bound, comparator, top_id, encoding):
        calls[{"<": "card_atmost", ">": "card_atleast", "=": "card_equals"}[comparator]] += 1
        return original_card_prepared(lits, bound, comparator, top_id, encoding)

    monkeypatch.setattr(PackedCardEnc, "encode_prepared", staticmethod(card_prepared))
    monkeypatch.setattr(CardEnc, "atmost", atmost)
    monkeypatch.setattr(CardEnc, "atleast", atleast)
    monkeypatch.setattr(CardEnc, "equals", ceq)
    original_prepared = PackedPBEnc.encode_prepared

    def prepared(lits, weights, bound, comparator, top_id, encoding, **kwargs):
        calls[{"<": "pb_leq", ">": "pb_geq", "=": "pb_equals"}[comparator]] += 1
        return original_prepared(lits, weights, bound, comparator, top_id, encoding, **kwargs)

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(prepared))
    monkeypatch.setattr(PBEnc, "leq", leq)
    monkeypatch.setattr(PBEnc, "geq", geq)
    monkeypatch.setattr(PBEnc, "equals", peq)

    return calls


def test_card_cache_atmost_reused_for_equivalent_constraints(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m &= a + b <= 1
    m._commit_pb()
    assert calls["structured_auto_leq"] == 1
    assert calls["amo"] == 1


def test_card_cache_equals_reused(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b == 1
    m &= a + b == 1
    m._commit_pb()
    assert calls["structured_auto_eq"] == 1
    # Exactly-one uses the shared builder once; the repeated constraint is cached.
    assert calls["structured_auto_leq"] == 0
    assert calls["amo"] == 1
    assert calls["card_equals"] == calls["card_atleast"] == calls["card_atmost"] == 0


def test_card_cache_atleast_reused(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b >= 1
    m &= a + b >= 1
    m._commit_pb()
    assert calls["structured_auto_leq"] == 1
    assert calls["amo"] == 1
    assert calls["card_atleast"] == 0


def test_pb_cache_leq_reused(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 3 * b <= 3
    m &= 2 * a + 3 * b <= 3
    m._commit_pb()
    assert calls["pb_leq"] == 1


def test_pb_cache_geq_reused(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 3 * b >= 3
    m &= 2 * a + 3 * b >= 3
    m._commit_pb()
    # Unified pipeline normalizes >= into a <= form over negated literals.
    assert calls["pb_leq"] == 1
    assert calls["pb_geq"] == 0


def test_pb_cache_equals_reused(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 3 * b == 3
    m &= 2 * a + 3 * b == 3
    m._commit_pb()
    assert calls["structured_auto_eq"] == 1
    assert calls["pb_equals"] == 1


def test_cache_key_distinguishes_bound(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m &= a + b <= 2
    m._commit_pb()
    # second one is trivial true (sum<=2 with two unit vars), so no extra call
    assert calls["structured_auto_leq"] == 1
    assert calls["amo"] == 1


def test_cache_key_distinguishes_op(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m &= a + b >= 1
    m._commit_pb()
    assert calls["structured_auto_leq"] == 2
    assert calls["amo"] == 2
    assert calls["card_atleast"] == 0


def test_cache_key_normalizes_literal_order(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m &= b + a <= 1
    m._commit_pb()
    assert calls["structured_auto_leq"] == 1
    assert calls["amo"] == 1


def test_cache_reused_when_model_grows_between_calls(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m.bool("z")
    m &= a + b <= 1
    m._commit_pb()
    assert calls["structured_auto_leq"] == 1
    assert calls["amo"] == 1


def test_cache_applies_for_obj_add_pbconstraint(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(2 * a + 3 * b <= 3, 3)
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(2 * a + 3 * b <= 3, 4)
    m._commit_pb()
    assert calls["pb_leq"] == 1


def test_cache_disabled_for_trivial_shortcircuit(monkeypatch):
    calls = _count_calls(monkeypatch)
    m = Model()
    a = m.bool("a")
    m &= 1 * a >= 0
    m &= 1 * a >= 0
    assert calls["card_atleast"] == 0
    assert calls["pb_geq"] == 0


def test_cache_entry_does_not_change_semantics_small_sat():
    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m &= a + b <= 1
    r = m.solve(incremental=False)
    assert r.ok


@pytest.mark.parametrize("post", ["deferred", "explicit", "same_constraint"])
def test_mutating_compiled_pb_group_does_not_modify_cached_encoding(post):
    m = Model()
    a, b, c = (m.bool() for _ in range(3))
    constraint = a + b <= 1
    group = constraint.clauses()
    group.extend(c, inplace=True)

    if post == "deferred":
        m &= a + b <= 1
    elif post == "explicit":
        m &= (a + b <= 1).clauses()
    else:
        m &= constraint.clauses()
    assert m.solve(assumptions=[~c, a, ~b]).status == "sat"
    assert m.solve(assumptions=[a, b]).status == "unsat"

    m &= group
    assert m.solve(assumptions=[~c]).status == "unsat"

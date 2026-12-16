import types

import pytest

import hermax.model as hm
from hermax.internal.card import CardEnc
from hermax.internal.pb import PBEnc
import hermax.encoder.pbamo as pbamo_mod
from hermax.encoder._packed import PBEnc as PackedPBEnc, CardEnc as PackedCardEnc, _ModelPBAMOEnc
from hermax.model import Model
from hermax.model.expressions import sum_expr


def _solve_ok(m: Model):
    r = m.solve()
    assert r.ok, f"expected satisfiable model, got status={r.status}"
    return r


def _patch_card_methods(monkeypatch, calls):
    real_atmost = CardEnc.atmost
    real_atleast = CardEnc.atleast
    real_equals = CardEnc.equals
    real_amo = pbamo_mod._append_amo

    def amo(cnf, lits, *, equality=False):
        calls.append(("amo", list(lits), equality, int(cnf.nv)))
        return real_amo(cnf, lits, equality=equality)

    def atmost(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        bound = kwargs.get("bound", args[1] if len(args) > 1 else None)
        top_id = kwargs.get("top_id", args[2] if len(args) > 2 else None)
        calls.append(("card.atmost", list(lits), int(bound), int(top_id)))
        return real_atmost(*args, **kwargs)

    def atleast(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        bound = kwargs.get("bound", args[1] if len(args) > 1 else None)
        top_id = kwargs.get("top_id", args[2] if len(args) > 2 else None)
        calls.append(("card.atleast", list(lits), int(bound), int(top_id)))
        return real_atleast(*args, **kwargs)

    def equals(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        bound = kwargs.get("bound", args[1] if len(args) > 1 else None)
        top_id = kwargs.get("top_id", args[2] if len(args) > 2 else None)
        calls.append(("card.equals", list(lits), int(bound), int(top_id)))
        return real_equals(*args, **kwargs)

    real_prepared = PackedCardEnc.encode_prepared

    def prepared(lits, bound, comparator, top_id, encoding, **kwargs):
        name = {"<": "card.atmost", ">": "card.atleast", "=": "card.equals"}[comparator]
        calls.append((name, list(lits), int(bound), int(top_id)))
        return real_prepared(lits, bound, comparator, top_id, encoding, **kwargs)

    monkeypatch.setattr(PackedCardEnc, "encode_prepared", staticmethod(prepared))
    monkeypatch.setattr(CardEnc, "atmost", staticmethod(atmost))
    monkeypatch.setattr(CardEnc, "atleast", staticmethod(atleast))
    monkeypatch.setattr(CardEnc, "equals", staticmethod(equals))
    monkeypatch.setattr(pbamo_mod, "_append_amo", amo)


def _patch_pb_methods(monkeypatch, calls):
    real_leq = PBEnc.leq
    real_geq = PBEnc.geq
    real_equals = PBEnc.equals

    def leq(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        weights = kwargs.get("weights", args[1] if len(args) > 1 else None)
        bound = kwargs.get("bound", args[2] if len(args) > 2 else None)
        top_id = kwargs.get("top_id", args[3] if len(args) > 3 else None)
        calls.append(("pb.leq", list(lits), list(weights), int(bound), int(top_id)))
        return real_leq(*args, **kwargs)

    def geq(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        weights = kwargs.get("weights", args[1] if len(args) > 1 else None)
        bound = kwargs.get("bound", args[2] if len(args) > 2 else None)
        top_id = kwargs.get("top_id", args[3] if len(args) > 3 else None)
        calls.append(("pb.geq", list(lits), list(weights), int(bound), int(top_id)))
        return real_geq(*args, **kwargs)

    def equals(*args, **kwargs):
        lits = kwargs.get("lits", args[0] if len(args) > 0 else None)
        weights = kwargs.get("weights", args[1] if len(args) > 1 else None)
        bound = kwargs.get("bound", args[2] if len(args) > 2 else None)
        top_id = kwargs.get("top_id", args[3] if len(args) > 3 else None)
        calls.append(("pb.equals", list(lits), list(weights), int(bound), int(top_id)))
        return real_equals(*args, **kwargs)

    real_prepared = PackedPBEnc.encode_prepared

    def prepared(lits, weights, bound, comparator, top_id, encoding, **kwargs):
        name = {"<": "pb.leq", ">": "pb.geq", "=": "pb.equals"}[comparator]
        calls.append((name, list(lits), list(weights), int(bound), int(top_id)))
        return real_prepared(lits, weights, bound, comparator, top_id, encoding, **kwargs)

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(prepared))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(leq))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(geq))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(equals))


def _patch_structured_auto(monkeypatch, calls):
    real_multi_leq = _ModelPBAMOEnc.multi_leq
    real_auto_leq = _ModelPBAMOEnc._auto_leq_prepared
    real_auto_eq = _ModelPBAMOEnc._auto_eq_prepared

    def wrapped_multi_leq(*args, **kwargs):
        lits = list(kwargs.get("lits", args[0] if len(args) > 0 else []))
        stubs = kwargs.get("stubs", args[1] if len(args) > 1 else [])

        # Heuristic to fill legacy fields for test assertions:
        # 1. Find the "main" PB constraint (one with non-unit weights)
        main_stub = next(
            (s for s in stubs if any(w != 1 for w in s.weights)), stubs[0] if stubs else None
        )
        weights = list(main_stub.weights) if main_stub else []
        bound = int(main_stub.bound) if main_stub else 0

        # 2. Extract structural groups from the stubs in this cluster
        amo_groups = []
        eo_groups = []
        for s in stubs:
            if s.bound == 1 and all(w in (0, 1) for w in s.weights):
                group = [lits[i] for i, w in enumerate(s.weights) if w == 1]
                if s.op == "<=":
                    amo_groups.append(group)
                else:
                    eo_groups.append(group)

        calls.append(
            (
                "structured.auto_leq",
                lits,
                weights,
                bound,
                amo_groups,
                eo_groups,
            )
        )
        return real_multi_leq(*args, **kwargs)

    monkeypatch.setattr(
        _ModelPBAMOEnc,
        "multi_leq",
        classmethod(lambda cls, *a, **kw: wrapped_multi_leq(*a, **kw)),
    )

    def wrapped_auto_leq(*args, **kwargs):
        calls.append(
            (
                "structured.auto_leq",
                list(kwargs["lits"]),
                list(kwargs["weights"]),
                int(kwargs["bound"]),
                [list(group) for group in kwargs["structure"].amo_groups],
                [list(group) for group in kwargs["structure"].eo_groups],
            )
        )
        return real_auto_leq(*args, **kwargs)

    monkeypatch.setattr(
        _ModelPBAMOEnc,
        "_auto_leq_prepared",
        classmethod(lambda cls, *a, **kw: wrapped_auto_leq(*a, **kw)),
    )

    def wrapped_auto_eq(*args, **kwargs):
        calls.append(
            (
                "structured.auto_eq",
                list(kwargs["lits"]),
                list(kwargs["weights"]),
                int(kwargs["bound"]),
                [list(group) for group in kwargs["structure"].amo_groups],
                [list(group) for group in kwargs["structure"].eo_groups],
            )
        )
        return real_auto_eq(*args, **kwargs)

    monkeypatch.setattr(
        _ModelPBAMOEnc,
        "_auto_eq_prepared",
        classmethod(lambda cls, *a, **kw: wrapped_auto_eq(*a, **kw)),
    )


def test_unit_coefficients_use_cardinality_atmost(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= a
    m &= a + b <= 1
    r = _solve_ok(m)

    assert r[a] is True
    assert r[b] is False
    assert [c[0] for c in calls] == ["structured.auto_leq", "amo"]
    kind, lits, weights, bound, _amo_groups, _eo_groups = calls[0]
    assert kind == "structured.auto_leq"
    assert sorted(abs(x) for x in lits) == sorted([a.id, b.id])
    assert weights == [1, 1]
    assert bound == 1


def test_weighted_coefficients_use_pb_leq(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= a
    m &= 2 * a + 3 * b <= 2
    r = _solve_ok(m)

    assert r[a] is True
    assert r[b] is False
    assert [c[0] for c in calls] == ["pb.leq"]
    kind, lits, weights, bound, _top = calls[0]
    assert kind == "pb.leq"
    assert sorted(weights) == [2, 3]
    assert sorted(abs(x) for x in lits) == sorted([a.id, b.id])
    assert bound == 2


def test_unit_coefficients_use_cardinality_equals(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= a
    m &= a + b == 1
    r = _solve_ok(m)

    assert r[a] is True
    assert r[b] is False
    kinds = [c[0] for c in calls]
    # Exactly-one bypasses grouping and uses the shared AMO/EO builder.
    assert kinds == ["structured.auto_eq", "amo"]


def test_weighted_coefficients_use_pb_equals(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= a
    m &= 2 * a + 3 * b == 2
    r = _solve_ok(m)

    assert r[a] is True
    assert r[b] is False
    assert [c[0] for c in calls] == ["structured.auto_eq", "pb.equals"]
    assert calls[1][3] == 2  # bound


def test_boolean_cardinality_structure_registers_on_commit_not_only_on_solve():
    m = Model()
    b = m.bool_vector("b", length=4)
    c_le = sum_expr(b) <= 1
    assert len(m._known_amo_groups) == 0
    assert len(m._known_eo_groups) == 0

    m &= c_le
    assert len(m._known_amo_groups) == 1
    assert len(m._known_eo_groups) == 0

    m2 = Model()
    b2 = m2.bool_vector("b", length=4)
    m2 &= sum_expr(b2) == 1
    assert len(m2._known_amo_groups) == 0
    assert len(m2._known_eo_groups) == 1


def test_conditioned_boolean_cardinality_never_registers_structure():
    m = Model()
    b = m.bool_vector("b", length=4)
    gate = m.bool("gate")
    m &= (sum_expr(b) <= 1).only_if(gate)
    assert len(m._known_amo_groups) == 0
    assert len(m._known_eo_groups) == 0
    m._commit_pb()
    assert len(m._known_amo_groups) == 0
    assert len(m._known_eo_groups) == 0

    m2 = Model()
    b2 = m2.bool_vector("b", length=4)
    gate2 = m2.bool("gate")
    m2 &= (sum_expr(b2) == 1).only_if(gate2)
    assert len(m2._known_amo_groups) == 0
    assert len(m2._known_eo_groups) == 0
    m2._commit_pb()
    assert len(m2._known_amo_groups) == 0
    assert len(m2._known_eo_groups) == 0


def test_mixed_int_bool_cardinality_registers_only_boolean_subset():
    m = Model()
    x = m.int("x", 0, 2)
    b = m.bool_vector("b", length=2)
    m.compile()
    m &= x + sum_expr(b) <= 1
    m.compile()
    assert len(m._known_amo_groups) == 1
    assert len(m._known_eo_groups) == 0
    group = next(iter(m._known_amo_groups.values()))
    assert sorted(abs(dim) for dim in group) == sorted([b[0].id, b[1].id])

    m2 = Model()
    x2 = m2.int("x", 0, 2)
    b2 = m2.bool_vector("b", length=2)
    m2.compile()
    m2 &= x2 + sum_expr(b2) == 1
    m2.compile()
    assert len(m2._known_amo_groups) == 1
    assert len(m2._known_eo_groups) == 0
    group2 = next(iter(m2._known_amo_groups.values()))
    assert sorted(abs(dim) for dim in group2) == sorted([b2[0].id, b2[1].id])


def test_strict_operators_map_to_adjusted_cardinality_bounds(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")
    d = m.bool("d")

    # < 2  => atmost bound 1
    m &= a + b < 2
    # > 1  => atleast bound 2
    m &= c + d > 1
    r = _solve_ok(m)

    assert r[c] is True and r[d] is True
    kinds = [c0 for c0, *_ in calls]
    assert kinds == ["structured.auto_leq", "amo", "structured.auto_leq", "card.atmost"]
    assert calls[0][3] == 1
    assert sorted(calls[2][1]) == sorted([-c.id, -d.id])
    assert calls[2][3] == 0


def test_negative_coefficients_normalize_by_flipping_literal_and_shifting_bound(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    # a - b <= 0  is equivalent to a <= b.
    m &= a
    m &= a - b <= 0
    r = _solve_ok(m)
    assert r[a] is True
    assert r[b] is True

    assert [c[0] for c in calls] == ["structured.auto_leq", "amo"]
    _kind, lits, _weights, bound, _amo_groups, _eo_groups = calls[0]
    # Normalization should produce unit-cardinality over [a, ~b] with bound 1.
    assert bound == 1
    assert a.id in [abs(x) for x in lits]
    assert b.id in [abs(x) for x in lits]
    assert any(x < 0 and abs(x) == b.id for x in lits)


def test_expr_vs_expr_with_unit_coeffs_still_uses_cardinality_dispatch(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")

    # a + b <= c + a  => b <= c
    m &= b
    m &= a + b <= c + a
    r = _solve_ok(m)
    assert r[b] is True
    assert r[c] is True
    assert [c0 for c0, *_ in calls] == ["structured.auto_leq", "amo"]


def test_expr_vs_expr_with_nonunit_coeffs_uses_pb_dispatch(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")

    # 2a + 3b >= a + 2c  => a + 3b >= 2c ; with c=true and a=false forces b=true.
    m &= ~a
    m &= c
    m &= 2 * a + 3 * b >= a + 2 * c
    r = _solve_ok(m)
    assert r[a] is False
    assert r[c] is True
    assert r[b] is True
    assert [c0 for c0, *_ in calls] == ["pb.leq"]


def test_gcd_reduction_unlocks_cardinality_for_uniform_weighted_leq(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    # 2a + 2b <= 3  <=> a + b <= 1  (cardinality after gcd reduction)
    m &= 2 * a + 2 * b <= 3
    _solve_ok(m)

    kinds = [c0 for c0, *_ in calls]
    assert kinds == ["structured.auto_leq", "amo"]
    _kind, _lits, _weights, bound, _amo_groups, _eo_groups = calls[0]
    assert bound == 1


def test_gcd_reduction_uses_ceil_for_geq_bounds(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    # 2a + 2b >= 3  <=> a + b >= 2 (ceil(3/2) = 2)
    m &= 2 * a + 2 * b >= 3
    r = _solve_ok(m)
    assert r[a] is True and r[b] is True

    kinds = [c0 for c0, *_ in calls]
    assert kinds == ["structured.auto_leq", "card.atmost"]
    _kind, lits, _weights, bound, _amo_groups, _eo_groups = calls[0]
    assert sorted(lits) == sorted([-a.id, -b.id])
    assert bound == 0


def test_gcd_reduction_equality_nondivisible_bound_becomes_contradiction(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 2 * b == 3
    r = m.solve()
    assert r.status == "unsat"
    # No encoder call should be needed for this contradiction.
    assert calls == []


def test_gcd_reduction_applies_before_cardinality_fastpath_on_expr_vs_expr(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")
    d = m.bool("d")

    # 2a + 2b <= 2c + 2d  => a + b <= c + d (unit after gcd)
    m &= a
    m &= b
    m &= ~c
    m &= ~d
    m &= 2 * a + 2 * b <= 2 * c + 2 * d
    r = m.solve()
    assert r.status == "unsat"
    # Depending on earlier fastpaths this may compile without encoders, but it
    # must not fall through to weighted PB after gcd normalization.
    assert all(not k.startswith("pb.") for k, *_ in calls)


def test_encoder_generated_aux_ids_are_imported_into_model_registry(monkeypatch):
    calls = []

    from hermax.encoder._compiled import EncodedConstraint
    from hermax.internal._clause_storage import ClauseStorage

    def fake_auto_leq(*args, **kwargs):
        calls.append(
            (
                "structured.auto_leq",
                list(kwargs["lits"]),
                list(kwargs["weights"]),
                int(kwargs["bound"]),
            )
        )
        # Force introduction of a fresh auxiliary var id (top_id + 1).
        top_id = int(kwargs["top_id"])
        return EncodedConstraint(ClauseStorage([(top_id + 1,)]), top_id + 1)

    monkeypatch.setattr(
        _ModelPBAMOEnc,
        "_auto_leq_prepared",
        classmethod(lambda cls, *a, **kw: fake_auto_leq(*a, **kw)),
    )

    # PB path should not be touched.
    def fail_pb(*args, **kwargs):  # pragma: no cover - sanity guard
        raise AssertionError("PB encoder should not be called in unit-coeff test")

    monkeypatch.setattr(PackedPBEnc, "encode_prepared", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "leq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "geq", staticmethod(fail_pb))
    monkeypatch.setattr(PBEnc, "equals", staticmethod(fail_pb))

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    top_before = max(a.id, b.id)

    m &= a + b <= 1
    x = m.bool("x")

    # PB/Card compilation is deferred until commit/solve, so user allocation
    # happens before encoder auxiliaries are introduced.
    assert x.id == top_before + 1
    assert calls == []

    # The fake clause [aux] should make the instance satisfiable.
    _solve_ok(m)
    assert calls and calls[0][0] == "structured.auto_leq"


def test_pb_is_deferred_until_commit(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= 2 * a + 3 * b <= 3
    assert calls == []

    m._commit_pb()
    assert [c[0] for c in calls] == ["pb.leq"]


def test_commit_pb_is_idempotent(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    m &= a + b <= 1
    m._commit_pb()
    m._commit_pb()

    assert [c[0] for c in calls] == ["structured.auto_leq", "amo"]


def test_soft_pb_is_deferred_until_commit(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")

    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        ref = m.obj.add_soft(2 * a + 3 * b <= 3, weight=5)

    assert len(ref.soft_ids) == 1
    assert len(m._soft) == 1
    assert calls == []

    m._commit_pb()

    assert [c[0] for c in calls] == ["pb.leq"]


def test_auto_pb_commit_triggers_immediate_hard_compile(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    m.set_auto_pb_commit(True)
    a = m.bool("a")
    b = m.bool("b")

    m &= a + b <= 1

    assert [c[0] for c in calls] == ["structured.auto_leq", "amo"]


def test_auto_pb_commit_triggers_immediate_soft_compile(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)

    m = Model()
    m.set_auto_pb_commit(True)
    a = m.bool("a")
    b = m.bool("b")

    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(2 * a + 3 * b <= 3, weight=5)

    assert [c[0] for c in calls] == ["pb.leq"]


def test_commit_pb_prioritizes_cardinality_before_structured_pb(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")
    d = m.bool("d")

    m &= a + b <= 1  # AMO candidate
    m &= b + c == 1  # EO candidate
    m &= 2 * a + 3 * b + 5 * d <= 6  # weighted PB should see both groups

    assert calls == []
    m._commit_pb()

    kinds = [c0 for c0, *_ in calls]
    weighted_idx = next(
        i
        for i, entry in enumerate(calls)
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    assert kinds[:weighted_idx] == ["structured.auto_leq", "amo", "structured.auto_eq", "amo"]
    weighted_call = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, lits, weights, bound, amo_groups, eo_groups = weighted_call
    assert sorted(abs(x) for x in lits) == sorted([a.id, b.id, d.id])
    assert sorted(weights) == [2, 3, 5]
    assert bound == 6
    assert amo_groups == [[a.id, b.id]]
    assert eo_groups == []


def test_commit_pb_routes_zero_amo_branch_through_structured_entry(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    lits = [m.bool(f"x{i}") for i in range(5)]

    m &= 2 * lits[0] + 3 * lits[1] + 4 * lits[2] + 5 * lits[3] + 6 * lits[4] <= 7
    m._commit_pb()

    assert [c0 for c0, *_ in calls] == ["structured.auto_leq", "pb.leq"]


def test_commit_pb_uses_structured_auto_for_nontrivial_amo_branch(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    lits = [m.bool(f"x{i}") for i in range(12)]

    # Create overlap candidates, but not enough to trivially reconstruct a single partition.
    m &= lits[0] + lits[1] + lits[2] <= 1
    m &= lits[1] + lits[2] + lits[3] <= 1
    m &= lits[4] + lits[5] == 1
    m &= lits[6] + lits[7] + lits[8] <= 1
    m &= lits[7] + lits[8] + lits[9] <= 1
    m &= (
        5 * lits[0]
        + 7 * lits[1]
        + 4 * lits[2]
        + 8 * lits[3]
        + 3 * lits[4]
        + 9 * lits[5]
        + 6 * lits[6]
        + 10 * lits[7]
        + 7 * lits[8]
        + 11 * lits[9]
        + 8 * lits[10]
        + 12 * lits[11]
        <= 35
    )

    m._commit_pb()

    kinds = [c0 for c0, *_ in calls]
    assert "structured.auto_leq" in kinds
    assert not any(k == "pb.leq" for k in kinds)
    structured_call = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured_call
    assert amo_groups == [
        [lits[0].id, lits[1].id, lits[2].id],
        [lits[1].id, lits[2].id, lits[3].id],
        [lits[6].id, lits[7].id, lits[8].id],
        [lits[7].id, lits[8].id, lits[9].id],
    ]
    assert eo_groups == [[lits[4].id, lits[5].id]]


def test_commit_pb_prioritizes_cardinality_harvesting_even_if_pb_was_added_first(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")
    d = m.bool("d")
    e = m.bool("e")
    f = m.bool("f")
    g = m.bool("g")
    h = m.bool("h")
    i = m.bool("i")
    j = m.bool("j")
    k = m.bool("k")
    l = m.bool("l")

    m &= (
        5 * a
        + 7 * b
        + 4 * c
        + 8 * d
        + 3 * e
        + 9 * f
        + 6 * g
        + 10 * h
        + 7 * i
        + 11 * j
        + 8 * k
        + 12 * l
        <= 35
    )
    m &= a + b + c <= 1
    m &= b + c + d <= 1
    m &= e + f == 1
    m &= g + h + i <= 1
    m &= h + i + j <= 1

    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured
    assert amo_groups == [
        [a.id, b.id, c.id],
        [b.id, c.id, d.id],
        [g.id, h.id, i.id],
        [h.id, i.id, j.id],
    ]
    assert eo_groups == [[e.id, f.id]]


def test_commit_pb_demotes_partial_eo_overlap_to_amo(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    lits = [m.bool(f"x{i}") for i in range(12)]
    m &= lits[0] + lits[1] + lits[2] == 1
    m &= (
        5 * lits[0]
        + 7 * lits[1]
        + 4 * lits[3]
        + 8 * lits[4]
        + 3 * lits[5]
        + 9 * lits[6]
        + 6 * lits[7]
        + 10 * lits[8]
        + 7 * lits[9]
        + 11 * lits[10]
        + 8 * lits[11]
        <= 35
    )

    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured
    assert [lits[0].id, lits[1].id] in amo_groups
    assert [lits[0].id, lits[1].id, lits[2].id] not in eo_groups


def test_commit_pb_uses_nonnullable_enum_domains_as_eo_candidates(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    enums = [m.enum(f"c{i}", choices=["r", "g", "b"], nullable=False) for i in range(4)]
    lits = []
    weights = []
    for i, enum in enumerate(enums):
        lits.extend([enum._choice_lits["r"], enum._choice_lits["g"], enum._choice_lits["b"]])
        weights.extend([10 + i, 20 + i, 30 + i])

    m &= sum(w * lit for w, lit in zip(weights, lits)) <= 70
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured
    assert amo_groups == []
    assert eo_groups == [
        [
            enums[0]._choice_lits["r"].id,
            enums[0]._choice_lits["g"].id,
            enums[0]._choice_lits["b"].id,
        ],
        [
            enums[1]._choice_lits["r"].id,
            enums[1]._choice_lits["g"].id,
            enums[1]._choice_lits["b"].id,
        ],
        [
            enums[2]._choice_lits["r"].id,
            enums[2]._choice_lits["g"].id,
            enums[2]._choice_lits["b"].id,
        ],
        [
            enums[3]._choice_lits["r"].id,
            enums[3]._choice_lits["g"].id,
            enums[3]._choice_lits["b"].id,
        ],
    ]


def test_commit_pb_uses_nullable_enum_domains_as_amo_candidates(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    enums = [m.enum(f"c{i}", choices=["r", "g", "b"], nullable=True) for i in range(4)]
    lits = []
    weights = []
    for i, enum in enumerate(enums):
        lits.extend([enum._choice_lits["r"], enum._choice_lits["g"], enum._choice_lits["b"]])
        weights.extend([10 + i, 20 + i, 30 + i])

    m &= sum(w * lit for w, lit in zip(weights, lits)) <= 70
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured
    assert amo_groups == [
        [
            enums[0]._choice_lits["r"].id,
            enums[0]._choice_lits["g"].id,
            enums[0]._choice_lits["b"].id,
        ],
        [
            enums[1]._choice_lits["r"].id,
            enums[1]._choice_lits["g"].id,
            enums[1]._choice_lits["b"].id,
        ],
        [
            enums[2]._choice_lits["r"].id,
            enums[2]._choice_lits["g"].id,
            enums[2]._choice_lits["b"].id,
        ],
        [
            enums[3]._choice_lits["r"].id,
            enums[3]._choice_lits["g"].id,
            enums[3]._choice_lits["b"].id,
        ],
    ]
    assert eo_groups == []


def test_commit_pb_uses_small_int_exact_value_family_as_eo_candidates(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    x = m.int("x", 0, 2)
    a = m.bool("a")
    m.compile()  # Native exact-value families on the physical ladder.
    eq0 = x == 0
    eq1 = x == 1
    eq2 = x == 2

    assert eq0.polarity is False
    assert eq0.id == x._threshold_lits[0].id
    assert eq2.polarity is True

    m &= 9 * eq0 + 7 * eq1 + 5 * eq2 + 4 * a <= 10
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, _lits, _weights, _bound, amo_groups, eo_groups = structured
    assert amo_groups == []
    assert eo_groups == [[m._lit_to_dimacs(eq0), m._lit_to_dimacs(eq1), m._lit_to_dimacs(eq2)]]


def test_commit_pb_does_not_expand_large_int_exact_value_family(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    x = m.int("x", 0, 20)
    a = m.bool("a")
    eq0 = x == 0
    eq1 = x == 1

    m &= 9 * eq0 + 7 * eq1 + 4 * a <= 10
    m.compile()

    assert [entry[0] for entry in calls] == ["structured.auto_leq", "pb.leq"]


def test_enumvector_bipartite_all_different_registers_value_column_for_later_pb(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    ev = m.enum_vector("e", length=3, choices=["a", "b", "c"])
    m &= ev.all_different(backend="bipartite")

    a0 = ev[0] == "a"
    a1 = ev[1] == "a"
    a2 = ev[2] == "a"

    m &= 2 * a0 + 3 * a1 + 5 * a2 <= 5
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    expected_group = sorted([m._lit_to_dimacs(a0), m._lit_to_dimacs(a1), m._lit_to_dimacs(a2)])
    observed_groups = [sorted(group) for group in structured[4]]
    assert expected_group in observed_groups


def test_intvector_bipartite_all_different_registers_value_column_for_later_pb(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    iv = m.int_vector("x", length=3, lb=0, ub=3)
    m &= iv.all_different(backend="bipartite")

    x0 = iv[0] == 0
    x1 = iv[1] == 0
    x2 = iv[2] == 0

    m &= 2 * x0 + 3 * x1 + 5 * x2 <= 5
    m.compile()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    expected_group = sorted([m._lit_to_dimacs(x0), m._lit_to_dimacs(x1), m._lit_to_dimacs(x2)])
    observed_groups = [sorted(group) for group in structured[4]]
    assert expected_group in observed_groups


def test_commit_pb_registers_signed_unit_card_groups_for_later_structured_overlap(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")

    m &= a + ~b <= 1
    m &= 7 * a + 5 * ~b + 4 * c <= 8
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, lits, weights, bound, amo_groups, eo_groups = structured
    assert sorted(lits) == sorted([a.id, -b.id, c.id])
    assert sorted(weights) == [4, 5, 7]
    assert bound == 8
    assert amo_groups == [[a.id, -b.id]]
    assert eo_groups == []


def test_commit_pb_registers_signed_exactly_one_groups_for_later_structured_overlap(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")

    m &= a + ~b == 1
    m &= 7 * a + 5 * ~b + 4 * c <= 8
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    _kind, lits, weights, bound, amo_groups, eo_groups = structured
    assert sorted(lits) == sorted([a.id, -b.id, c.id])
    assert sorted(weights) == [4, 5, 7]
    assert bound == 8
    assert amo_groups == []
    assert eo_groups == [[a.id, -b.id]]


def test_signed_unit_card_groups_persist_across_solve_boundaries(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    a = m.bool("a")
    b = m.bool("b")
    c = m.bool("c")

    m &= a + ~b <= 1
    _solve_ok(m)
    m &= 7 * a + 5 * ~b + 4 * c <= 8
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    assert [sorted(group) for group in structured[4]] == [[-b.id, a.id]]
    assert structured[5] == []


def test_small_int_exact_value_family_persists_across_solve_boundaries(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    x = m.int("x", 0, 2)
    a = m.bool("a")
    m.compile()  # Native exact-value families on the physical ladder.
    eq0 = x == 0
    eq1 = x == 1
    eq2 = x == 2

    m &= 9 * eq0 + 7 * eq1 + 5 * eq2 <= 10
    _solve_ok(m)
    m &= 9 * eq0 + 7 * eq1 + 5 * eq2 + 4 * a <= 10
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    assert structured[4] == []
    assert structured[5] == [[m._lit_to_dimacs(eq0), m._lit_to_dimacs(eq1), m._lit_to_dimacs(eq2)]]


def test_commit_pb_uses_small_int_exact_value_family_with_both_boundaries(monkeypatch):
    calls = []
    _patch_card_methods(monkeypatch, calls)
    _patch_pb_methods(monkeypatch, calls)
    _patch_structured_auto(monkeypatch, calls)

    m = Model()
    x = m.int("x", 0, 3)
    a = m.bool("a")
    m.compile()  # Native exact-value families on the physical ladder.
    eq0 = x == 0
    eq1 = x == 1
    eq2 = x == 2
    eq3 = x == 3

    assert eq0.polarity is False
    assert eq0.id == x._threshold_lits[0].id
    assert eq3.polarity is True
    assert eq3.id == x._threshold_lits[-1].id

    m &= 9 * eq0 + 7 * eq1 + 5 * eq2 + 3 * eq3 + 4 * a <= 10
    m._commit_pb()

    structured = next(
        entry
        for entry in calls
        if entry[0] == "structured.auto_leq" and any(w != 1 for w in entry[2])
    )
    assert structured[4] == []
    assert structured[5] == [
        [
            m._lit_to_dimacs(eq0),
            m._lit_to_dimacs(eq1),
            m._lit_to_dimacs(eq2),
            m._lit_to_dimacs(eq3),
        ]
    ]

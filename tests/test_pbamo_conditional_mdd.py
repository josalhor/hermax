"""Native guarding and small structured routing regressions."""

import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.encoder import pbamo
from hermax.encoder._packed import _ModelPBAMOEnc
from hermax.internal import _pbamo
from hermax.model import Model


def up(rows, assumptions):
    known = set(assumptions)
    while True:
        units = set()
        for row in rows:
            if any(l in known for l in row):
                continue
            remaining = set(l for l in row if -l not in known)
            if not remaining:
                return None
            if len(remaining) == 1:
                units.update(remaining)
        if any(-l in known or -l in units for l in units):
            return None
        if units <= known:
            return known
        known.update(units)


@pytest.mark.parametrize("encoder", ["mdd", "gswc", "rggt", "ggpw", "glpw", "gmto"])
@pytest.mark.parametrize(
    "weights,bound",
    [
        ([1, 1, 1, 1, 1, 1], 2),
        ([4, 3, 5, 2, 6, 1], 6),
        ([0, 3, 9, 2, 6, 0], 5),
        ([4, 3, 5, 2, 6, 1], 0),
    ],
)
@pytest.mark.parametrize("conditions", [[7], [-7, 8], [1, -7], [7, -7]])
def test_native_conditionals(encoder, weights, bound, conditions):
    lits = [1, -2, 3, 4, -5, 6]
    groups = [lits[:2], lits[2:4], lits[4:]]
    args = (list(zip(lits, weights)), groups, bound, 8, encoder, False)
    hard, top = _pbamo.encode_leq(*args)
    old = [row + [-l for l in conditions] for row in hard]
    new, nt = _pbamo.encode_leq(*args, conditionals=conditions)
    packed, pt = _pbamo._encode_leq_packed(*args, conditionals=conditions)
    assert top == nt == pt
    assert list(map(tuple, packed)) == list(map(tuple, new))
    tracked, tracked_top, enforcement = _pbamo._encode_leq_packed(*args, track_enforcement=True)
    assert tracked_top == top and list(map(tuple, tracked)) == list(map(tuple, hard))
    assert tuple(sorted(set(enforcement))) == enforcement
    assert new == [
        row + [-l for l in conditions] if i in enforcement else row for i, row in enumerate(hard)
    ]
    # Every unguarded definition is satisfiable by setting new auxiliaries true.
    assert all(any(l > 8 for l in row) for i, row in enumerate(hard) if i not in enforcement)
    assert len(new) == len(old)
    assert all(tuple(x) == tuple(y) or tuple(x) == tuple(h) for x, y, h in zip(new, old, hard))
    assert _pbamo.encode_leq(*args, conditionals=[]) == (hard, top)
    amos = [[-a, -b] for g in groups for a, b in itertools.combinations(g, 2)]
    old += amos
    new += amos
    with Solver(bootstrap_with=new) as solver:
        for vals in itertools.product((-1, 1), repeat=8):
            ass = {i * v for i, v in enumerate(vals, 1)}
            expected = all(sum(l in ass for l in g) <= 1 for g in groups)
            expected &= (
                not all(l in ass for l in conditions)
                or sum(w for l, w in zip(lits, weights) if l in ass) <= bound
            )
            assert solver.solve(assumptions=list(ass)) == expected
    rng = random.Random(106)
    for _ in range(80):
        ass = {
            v * rng.choice((-1, 1))
            for v in rng.sample(range(1, top + 1), rng.randrange(min(top, 6) + 1))
        }
        before, after = up(old, ass), up(new, ass)
        assert after is None or before is not None and before <= after
        active = ass | set(conditions)
        if not any(-l in active for l in active):
            assert up(old, active) == up(new, active)


def test_native_guard_reserves_id_and_requires_external_amos():
    rows, top = _pbamo.encode_leq([(1, 3)], [[1]], 1, 1, "mdd", False, conditionals=[10])
    assert rows == [[-1, -10]] and top == 10
    for enc, emit in [("rggt", True), ("mdd", True)]:
        with pytest.raises(RuntimeError):
            _pbamo.encode_leq([(1, 3)], [[1]], 1, 1, enc, emit, conditionals=[10])


@pytest.mark.parametrize(
    "weights,bound",
    [
        ([1] * 8, 2),
        ([2, 3, 4, 5, 6, 7, 8, 9], 12),
        ([10000, 10001, 2, 3, 10002, 10003, 1, 2], 10004),
    ],
)
def test_small_hard_structured_route(monkeypatch, weights, bound):
    groups = [[1, 2], [3, 4], [5, 6], [7, 8]]
    calls = []
    original = _ModelPBAMOEnc._encode_leq_native

    def record(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(_ModelPBAMOEnc, "_encode_leq_native", staticmethod(record))
    kw = dict(lits=list(range(1, 9)), weights=weights, bound=bound, groups=groups, top_id=8)
    cnf = _ModelPBAMOEnc.auto_leq(**kw)
    assert len(calls) == 1 and calls[0]["encoder"] == "mdd"
    assert not calls[0]["emit_amo"]
    amos = [[-x, -y] for g in groups for x, y in itertools.combinations(g, 2)]
    with Solver(bootstrap_with=[*cnf.clauses, *amos]) as solver:
        for vals in itertools.product((0, 1), repeat=8):
            want = all(sum(vals[l - 1] for l in g) <= 1 for g in groups)
            want &= sum(w * v for w, v in zip(weights, vals)) <= bound
            assert solver.solve(assumptions=[l if v else -l for l, v in enumerate(vals, 1)]) == want
    calls.clear()
    _ModelPBAMOEnc.auto_eq(**kw)
    assert not calls  # Small-hard preference must not redirect equality.
    calls.clear()
    _ModelPBAMOEnc.auto_leq(**kw, _conditions=(9,))
    assert not calls  # Existing small guarded selection remains intact.


@pytest.mark.parametrize("flush", [False, True])
@pytest.mark.parametrize("post_hard", [False, True])
def test_cached_guarded_and_hard_compiler_routes(flush, post_hard):
    m = Model()
    x = m.bool_vector("x", 8)
    p, q, f = m.bool(), m.bool(), m.bool()
    for i in range(0, 8, 2):
        m &= sum(x[i : i + 2]) <= 1
    weights = [2, 3, 4, 5, 6, 7, 8, 9]
    c = sum(w * l for w, l in zip(weights, x)) <= 12
    m &= c.only_if(p)
    if flush:
        m.compile()
    m &= c.only_if(~q)
    m &= c.iff(f)
    if post_hard:
        m &= c
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for vals in itertools.product((0, 1), repeat=8):
            group_ok = all(sum(vals[i : i + 2]) <= 1 for i in range(0, 8, 2))
            truth = sum(w * v for w, v in zip(weights, vals)) <= 12
            for pv, qv, fv in itertools.product((0, 1), repeat=3):
                want = group_ok and (not pv or truth) and (qv or truth) and fv == truth
                want &= not post_hard or truth
                ass = [
                    lit.id if v else -lit.id for lit, v in zip([*x, p, q, f], (*vals, pv, qv, fv))
                ]
                assert solver.solve(assumptions=ass) == want


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize("prior_fact", [False, True])
def test_weighted_inferred_fact_cannot_justify_its_own_encoding(equality, prior_fact):
    m = Model()
    x = m.bool_vector("x", 4)
    y = m.bool()
    if prior_fact:
        m &= x[0] + x[1] <= 1
    expr = sum(x) + 2 * ~y
    m &= expr == 1 if equality else expr <= 1
    # Fact may be used immediately by other constraints, but must have
    # an independent enforcing encoding (not a circular assumption).
    assert tuple(sorted([*(l.id for l in x), -y.id])) in (
        m._known_eo_groups if equality else m._known_amo_groups
    )
    m &= 3 * x[0] + 4 * x[2] + 5 * x[3] <= 7
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for vals in itertools.product((0, 1), repeat=5):
            total = sum(vals[:4]) + 2 * (not vals[4])
            expected = total == 1 if equality else total <= 1
            expected &= not prior_fact or vals[0] + vals[1] <= 1
            expected &= 3 * vals[0] + 4 * vals[2] + 5 * vals[3] <= 7
            ass = [lit.id if v else -lit.id for lit, v in zip([*x, y], vals)]
            assert solver.solve(assumptions=ass) == expected


@pytest.mark.parametrize("encoder", ["mdd", "gswc", "rggt", "ggpw", "glpw", "gmto"])
@pytest.mark.parametrize("post_hard", [False, True])
def test_conditional_cache_reuses_native_definitions(monkeypatch, encoder, post_hard):
    m = Model()
    x = m.bool_vector("x", 12)
    p, q = m.bool(), m.bool()
    for i in range(0, 12, 3):
        m &= sum(x[i : i + 3]) <= 1
    m.compile()
    monkeypatch.setattr(pbamo, "_choose_portfolio_prepared", lambda *args: "pbamo")
    monkeypatch.setattr(pbamo, "_choose_encoding_prepared", lambda *args: encoder)
    calls = []
    original = _ModelPBAMOEnc._encode_leq_native

    def counted(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(_ModelPBAMOEnc, "_encode_leq_native", staticmethod(counted))
    weights = [2, 3, 4] * 4
    c = sum(w * l for w, l in zip(weights, x)) <= 8
    m &= c.only_if(p)
    m.compile()
    top = m._top_id()
    m &= c.only_if(~q).clauses()
    m.compile()
    assert len(calls) == 1
    assert calls[0]["encoder"] == encoder
    assert m._top_id() == top
    hard = c.clauses()
    from hermax.model.compilation.compiled_constraint import CompiledConstraint

    (compiled,) = (
        entry for entry in m._pb_clause_cache.values() if entry.enforcement_rows is not None
    )
    assert isinstance(compiled, CompiledConstraint)
    indices = compiled.enforcement_rows
    original_rows = list(hard.iter_enforcement_dimacs())
    gated = compiled.materialize((p, ~q))
    assert list(gated.iter_enforcement_dimacs()) == [
        (*row, -p.id, q.id) if i in indices else row for i, row in enumerate(original_rows)
    ]
    # Generic CNF gating retains its original literal-level contract.
    assert list(hard.only_if(p).iter_enforcement_dimacs()) == [
        (*row, -p.id) for row in original_rows
    ]
    hard.extend(p, inplace=True)
    assert not hasattr(hard, "_pb_enforcement")
    assert list(compiled.materialize().iter_enforcement_dimacs()) == original_rows
    assert list(c.clauses().iter_enforcement_dimacs()) == original_rows
    if post_hard:
        m &= c
    cnf = m.to_cnf()
    assert len(calls) == 1 and m._top_id() == top
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for choices in itertools.product(range(4), repeat=4):
            chosen = {3 * i + j for i, j in enumerate(choices) if j < 3}
            truth = sum(weights[i] for i in chosen) <= 8
            for pv, qv in itertools.product((False, True), repeat=2):
                ass = [lit.id if i in chosen else -lit.id for i, lit in enumerate(x)]
                ass += [p.id if pv else -p.id, q.id if qv else -q.id]
                assert solver.solve(assumptions=ass) == (
                    (not pv or truth) and (qv or truth) and (not post_hard or truth)
                )


@pytest.mark.parametrize("encoder", ["mdd", "gswc", "rggt", "ggpw", "glpw", "gmto"])
def test_direct_reification_guard_routes(monkeypatch, encoder):
    m = Model()
    x = m.bool_vector("x", 12)
    flag, gate = m.bool(), m.bool()
    for i in range(0, 12, 3):
        m &= sum(x[i : i + 3]) <= 1
    m.compile()
    monkeypatch.setattr(pbamo, "_choose_portfolio_prepared", lambda *args: "pbamo")
    monkeypatch.setattr(pbamo, "_choose_encoding_prepared", lambda *args: encoder)
    weights = [2, 3, 4] * 4
    c = sum(w * l for w, l in zip(weights, x)) <= 8
    m &= c.only_if(gate).iff(flag)
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as solver:
        for choices in itertools.product(range(4), repeat=4):
            chosen = {3 * i + j for i, j in enumerate(choices) if j < 3}
            truth = sum(weights[i] for i in chosen) <= 8
            for fv, gv in itertools.product((False, True), repeat=2):
                ass = [lit.id if i in chosen else -lit.id for i, lit in enumerate(x)]
                ass += [flag.id if fv else -flag.id, gate.id if gv else -gate.id]
                assert solver.solve(assumptions=ass) == (fv == (not gv or truth))


def test_guardable_encoding_is_an_explicit_compiler_request():
    from hermax.encoder._compiled import EncodedConstraint
    from hermax.model.expressions import ClauseGroup

    kw = dict(
        lits=list(range(1, 9)),
        weights=[2, 3, 4, 5, 6, 7, 8, 9],
        bound=12,
        groups=[[1, 2], [3, 4], [5, 6], [7, 8]],
        top_id=8,
    )
    ordinary = _ModelPBAMOEnc.auto_leq(**kw)
    compiled = _ModelPBAMOEnc.auto_leq(**kw, _track_enforcement=True)
    assert isinstance(ordinary, EncodedConstraint)
    assert ordinary.enforcement_rows is None
    assert isinstance(compiled, EncodedConstraint)
    assert ordinary.nv == compiled.nv
    assert list(ordinary.clauses) == list(compiled.clauses)
    assert compiled.enforcement_rows
    assert len(compiled.enforcement_rows) < len(compiled.clauses)
    assert "_pb_enforcement" not in ClauseGroup.__slots__
    assert not hasattr(ordinary, "_pb_enforcement")
    # Guard metadata must never be smuggled into public CNF results.
    assert not isinstance(pbamo.PBAMOEnc.auto_leq(**kw), EncodedConstraint)

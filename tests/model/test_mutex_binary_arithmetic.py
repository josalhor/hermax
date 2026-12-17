"""Exact signed AMO facts at the binary arithmetic lowering boundary."""

from itertools import product
import operator
from random import Random

import pytest
from pysat.solvers import Solver

from hermax.internal.structure_facts import StructureFacts
from hermax.model import Model, sum_expr
from hermax.model.integer import binary


def test_mutex_partition_is_signed_disjoint_and_bounded():
    owner, other = object(), object()
    facts = StructureFacts()
    facts.register([4, -5, 6], exactly_one=True)
    facts.register([6, 7, 8])
    # 1 and 2 are aliases of the same value, not mutually exclusive.
    owners = {1: (owner, 0), 2: (owner, 0), -3: (owner, 1), 9: (other, 0)}
    lits = [1, 2, -3, 3]  # opposite signs are conservatively left native
    assert not facts.disjoint_mutex_partition(lits, owners)
    lits = [1, 2, -3, 4, -5, 6, 7, 8, 9, 10]
    groups = facts.disjoint_mutex_partition(lits, owners)
    assert (1, -3) in groups and (2,) in groups
    assert (4, -5, 6) in groups and (7, 8) in groups
    assert sorted(x for g in groups for x in g) == sorted(lits)
    assert not facts.disjoint_mutex_partition(lits, owners, work=2)
    assert facts.disjoint_mutex_partition(lits, owners, work=len(lits)) == (
        (1, -3),
        *((x,) for x in lits if x not in (1, -3)),
    )


def _build(mode, op, barrier=False):
    m = Model()
    m.set_integer_binary_threshold(2)
    x, y = m.int("x", -1, 3), m.int("y", 0, 4)
    z = m.int("z", 0, 31)
    g = m.bool("g")
    a, b, c = (m.bool(n) for n in ("a", "b", "c"))
    m &= sum_expr([a, b, c]) <= 1
    if barrier:
        m.compile()
    fx = (2, 7, 4, 9, 1)
    fy = (3, 5, 8, 6, 2)
    # Signed coefficients and signed literals, not just positive indicators.
    total = (
        sum_expr(w * (x == v) for v, w in zip(range(-1, 4), fx))
        + sum_expr(w * (y == v) for v, w in enumerate(fy))
        + 3 * a
        + 5 * b
        + 7 * c
        - 2 * ~(x == 0)
    )
    predicate = op(total, z)
    if mode == "hard":
        m &= predicate
    elif mode == "guard":
        m &= predicate.only_if(g)
    elif mode == "iff":
        m &= predicate.iff(g)
    else:
        m &= {
            operator.le: operator.gt,
            operator.ge: operator.lt,
            operator.eq: operator.ne,
            operator.ne: operator.eq,
        }[op](total, z)
    return m, x, y, z, g, (a, b, c), fx, fy


@pytest.mark.parametrize("op", [operator.le, operator.ge, operator.eq, operator.ne])
@pytest.mark.parametrize("mode", ["hard", "guard", "iff", "negated"])
@pytest.mark.parametrize("barrier", [False, True])
def test_binary_mutex_projected_models(op, mode, barrier):
    m, x, y, z, g, flags, fx, fy = _build(mode, op, barrier)
    # Allocate all exact value predicates before export, so assumptions need
    # no extra clauses and the SAT oracle sees the complete model.
    vals = {id(v): [m._lit_to_dimacs(v == i) for i in range(v.lb, v.ub + 1)] for v in (x, y, z)}
    cnf = m.to_cnf()
    with Solver(bootstrap_with=cnf.clauses) as sat:
        for i, j, which, on in product(range(-1, 4), range(5), range(4), (False, True)):
            total = fx[i + 1] + fy[j] + (0, 3, 5, 7)[which] - 2 * (i != 0)
            for k in sorted({0, 31, max(0, total - 1), total, min(31, total + 1)}):
                ass = [vals[id(x)][i + 1], vals[id(y)][j], vals[id(z)][k], g.id if on else -g.id]
                ass.extend(f.id if which == q else -f.id for q, f in enumerate(flags, 1))
                truth = op(total, k)
                expected = {
                    "hard": truth,
                    "guard": not on or truth,
                    "iff": on == truth,
                    "negated": not truth,
                }[mode]
                assert sat.solve(assumptions=ass) == expected


def test_binary_mutex_encoding_reduces_size_without_losing_sampled_propagation(monkeypatch):
    def build():
        m = Model()
        m.set_integer_binary_threshold(2)
        xs = [m.int(f"x{i}", 0, 5) for i in range(3)]
        z = m.int("peak", 0, 2047)
        weights = ((0, 23, 39), (0, 24, 31), (0, 31, 24))
        terms = [w * (x == v) for x, ws in zip(xs, weights) for v, w in enumerate(ws) if w]
        probes = [m._lit_to_dimacs(x == v) for x in xs for v in range(6)]
        m &= sum_expr(terms) <= z
        m.compile()
        probes += list(z._physical_integer()._binary_view)
        return m, m.to_cnf(), probes

    m, new, nd = build()
    assert m._semantic.coverage["binary_mutex_comparisons"]
    with monkeypatch.context() as patch:
        patch.setattr(binary, "_mutex_candidate", lambda *a: None)
        _, old, od = build()
    assert new.nv < old.nv and len(new.clauses) < len(old.clauses)
    rng = Random(72)
    with Solver(bootstrap_with=old.clauses) as before, Solver(bootstrap_with=new.clauses) as after:
        for _ in range(1000):
            selection = rng.sample(range(len(nd)), rng.randrange(1, 10))
            signs = [rng.choice((-1, 1)) for _ in selection]
            ok, forced = before.propagate(assumptions=[od[i] * s for i, s in zip(selection, signs)])
            valid, implied = after.propagate(
                assumptions=[nd[i] * s for i, s in zip(selection, signs)]
            )
            assert not (not ok and valid)
            if ok and valid:
                for p, q in zip(od, nd):
                    if p in forced:
                        assert q in implied
                    if -p in forced:
                        assert -q in implied


def test_guarded_amo_is_not_a_binary_arithmetic_fact():
    m = Model()
    m.set_integer_binary_threshold(2)
    a, b, c, g = (m.bool(n) for n in ("a", "b", "c", "g"))
    z = m.int("z", 0, 31)
    m &= (sum_expr([a, b, c]) <= 1).only_if(g)
    m.compile()
    m &= z == 7 * a + 8 * b + 9 * c
    try:
        assert m.solve(assumptions=[a, b, c, ~g, z == 24]).ok
        assert not m.solve(assumptions=[a, b, c, g]).ok
        assert m.solve(assumptions=[a, ~b, ~c, g, z == 7]).ok
    finally:
        m.close_incremental()

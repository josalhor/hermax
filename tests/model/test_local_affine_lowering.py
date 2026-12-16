"""Native lowering of local affine certificates, with public guards intact."""
from itertools import product

import pytest

from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
def test_constant_scoped_comparisons(threshold):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    a, b, c = m.bool("a"), m.bool("b"), m.bool("c")
    m &= (x + 5 <= y).only_if(a).only_if(~b)
    m &= (x + 5 >= y).only_if(c)
    m &= (x + y == 9).iff(b)
    m.compile()
    assert m._semantic.coverage["local_affine_constants"] >= 3
    try:
        for i, j, av, bv, cv in product(range(4), range(4), (False, True), (False, True), (False, True)):
            result = m.solve(assumptions=[x == i, y == j, a if av else ~a,
                                         b if bv else ~b, c if cv else ~c])
            assert result.ok == (not av and not bv)
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("guarded", [False, True])
def test_covering_clipping_signed_domains(threshold, guarded):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    x, y, z = m.int("x", -2, 1), m.int("y", 0, 3), m.int("z", 0, 2)
    g = m.bool("g")
    constraint = 100*x + 7*y + 4*z >= -189
    m &= constraint.only_if(g) if guarded else constraint
    m.compile()
    assert m._semantic.coverage["local_affine_clipped"] == 1
    try:
        for i, j, k, active in product(range(-2, 2), range(4), range(3), (False, True)):
            result = m.solve(assumptions=[x == i, y == j, z == k, g if active else ~g])
            assert result.ok == ((guarded and not active) or 100*i + 7*j + 4*k >= -189)
    finally:
        m.close_incremental()


def test_no_self_justifying_guard_removal():
    m = Model()
    x = m.int("x", 0, 4)
    g = m.bool("g")
    m &= (x <= 1).only_if(g)
    m.compile()
    assert not m._semantic.coverage["local_affine_constants"]
    try:
        assert m.solve(assumptions=[x == 4, ~g]).ok
        assert not m.solve(assumptions=[x == 4, g]).ok
    finally:
        m.close_incremental()


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("threshold", [None, 2])
def test_affine_substitution_preserves_public_assignments(incremental, threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    x, y, z = (m.int(n, 0, 15) for n in ("x", "y", "z"))
    m &= x+y+z == 15
    if incremental:
        m.compile()
    m &= 5*x+2*y+z == 51
    m.compile()
    assert m._semantic.coverage["affine_substitutions"] > 0
    expected = {(a, b, 15-a-b) for a in range(16) for b in range(16-a)
                if 4*a+b == 36}
    try:
        for a in range(16):
            r = m.solve(assumptions=[x == a])
            assert r.ok == any(w[0] == a for w in expected)
            if r.ok:
                assert (r[x], r[y], r[z]) in expected
        for a, b, c in expected:
            assert m.solve(assumptions=[x == a, y == b, z == c]).ok
        m &= x <= 8
        r = m.solve()
        assert r.ok and (r[x], r[y], r[z]) in expected and r[x] <= 8
    finally:
        m.close_incremental()

from __future__ import annotations

from hermax.model import Model


def test_intset_contains_intvar_edge_branches():
    m = Model()
    s = m.int_set("s", lb=5, ub=6)
    x = m.int("x", lb=0, ub=3)
    b0 = s.contains(x)
    assert b0 is m._get_bool_constant_literal(False)

    m2 = Model()
    s2 = m2.int_set("s2", lb=2, ub=4)
    x2 = m2.int("x2", lb=2, ub=2)  # singleton domain value 2
    b1 = s2.contains(x2)
    assert b1 is s2.contains(2)
    assert s2.contains(x2) is b1


def test_contains_only_visits_values_in_the_physical_domain():
    class IndexedUniverse(tuple):
        def __iter__(self):
            raise AssertionError("scanned the entire universe")

    m = Model()
    s = m.int_set("s", values=range(0, 1000, 2))
    s.universe = IndexedUniverse(s.universe)
    x = m.int("x", -10, 1010)
    member = s.contains(x)
    m &= x >= 497
    m &= x <= 499
    m &= member
    result = m.solve()
    assert result.ok and result[x] == 498 and result[s.contains(498)]

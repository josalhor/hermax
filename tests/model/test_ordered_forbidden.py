"""End-to-end tests for factoring a complete arithmetic exclusion family."""

from itertools import combinations

import pytest
from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
def test_ordered_family_preserves_all_projected_assignments(threshold):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    xs = m.int_vector("x", 6, 1, 12)
    for i in range(5):
        m &= xs[i] < xs[i+1]
    for i, j, k in combinations(range(6), 3):
        m &= xs[i] + xs[k] != 2*xs[j]
    assert all(x._encoding_pending for x in xs)
    m.compile()
    assert m._semantic.coverage["ordered_exclusions_factored"] == 20
    try:
        for values in combinations(range(1, 13), 6):
            expected = all(a+c != 2*b for a, b, c in combinations(values, 3))
            result = m.solve(assumptions=[x == v for x, v in zip(xs, values)])
            assert result.ok is expected, values
        # The strict order is retained, not merely assumed by the replacement.
        assert not m.solve(assumptions=[xs[0] == 3, xs[1] == 2]).ok
    finally:
        m.close_incremental()


def test_incomplete_family_is_not_factored():
    m = Model()
    m.set_strict_compilation(True)
    xs = m.int_vector("x", 6, 1, 12)
    for i in range(5):
        m &= xs[i] < xs[i+1]
    for i, j, k in list(combinations(range(6), 3))[:-1]:
        m &= xs[i] + xs[k] != 2*xs[j]
    m.compile()
    assert not m._semantic.coverage["ordered_exclusions_factored"]
    m.close_incremental()

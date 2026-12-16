"""Native integration of guarded conservation with strict lazy compilation."""

import itertools
import pytest
from hermax.model import Model


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("active", [False, True])
def test_gated_copy_sum_is_enforced_and_preserves_models(threshold, active):
    m = Model()
    m.set_strict_compilation(True)
    m.set_integer_binary_threshold(threshold)
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    p, q = m.int("p", 0, 3), m.int("q", 0, 3)
    gate = m.bool("gate")
    g = gate if active else ~gate
    m &= x + 2 * y == 3
    for source, target in ((x, p), (y, q)):
        m &= (target == source).only_if(g)
        m &= (target == 0).only_if(~g)
    assert all(v._encoding_pending for v in (x, y, p, q))
    m.compile()
    assert any(e.label == "gated_conservation" for e in m._semantic.session.facts.rows)
    try:
        for a, b, c, d, on in itertools.product(range(4), range(4), range(4), range(4), (False, True)):
            expected = a + 2*b == 3 and (c, d) == ((a, b) if on == active else (0, 0))
            result = m.solve(assumptions=[x == a, y == b, p == c, q == d, gate if on else ~gate])
            assert result.ok is expected
    finally:
        m.close_incremental()

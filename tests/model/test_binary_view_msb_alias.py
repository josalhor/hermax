"""The most significant bit of an order domain is an existing threshold."""

from itertools import product

import pytest
from pysat.solvers import Solver

from hermax.encoder._integer_sum.encoding import bit_channels, channel_cost
from hermax.model import Model
from hermax.model.integer.views import binary_view_ready


@pytest.mark.parametrize("width", range(2, 34))
def test_msb_alias_and_exact_channel(width):
    m = Model()
    m.set_integer_binary_threshold(None)
    x = m.int("x", -7, width - 7)
    with m.physical_inspection():
        chain = list(x._threshold_ids())
        top = m._top_id()
        bits = x._get_binary_view()
    rank = 1 << (width.bit_length() - 1)
    assert bits[-1] == chain[rank - 1]
    assert m._top_id() == top + width.bit_length() - 1
    assert bits[-1] not in m._pending_literal_defs
    assert len(list(bit_channels(chain, bits))) == len(bits) - 1
    assert sum(len(c) for _, c in bit_channels(chain, bits)) == channel_cost(width) - 2
    assert not binary_view_ready(x)
    for bit in bits[:-1]:
        literal = m._dimacs_to_lit(bit)
        m &= literal | ~literal
    assert binary_view_ready(x)
    assert m._dimacs_to_lit(bits[-1]) is (x >= x.lb + rank)
    cnf = m.to_cnf()
    with Solver(name="g4", bootstrap_with=cnf.clauses) as s:
        for value in range(width + 1):
            ass = [l if i < value else -l for i, l in enumerate(chain)]
            encoded = [l if value & (1 << i) else -l for i, l in enumerate(bits)]
            assert s.solve(assumptions=ass + encoded)
            for bit in encoded:
                assert not s.solve(assumptions=ass + [-bit])


def test_msb_alias_after_incremental_binding():
    m = Model()
    m.set_integer_binary_threshold(None)
    # This tests identity with an existing physical ladder, not compressed
    # semantic predicates whose public IDs are independent of primary bits.
    m.set_eager_compilation(True)
    x = m.int("x", -3, 4)
    m &= x >= -1
    assert m.solve(incremental=True, backend="sat").ok
    bits = x._get_binary_view()
    assert bits[-1] == (x >= 1).id
    m &= m._dimacs_to_lit(bits[-1])
    assert m.solve(incremental=True, backend="sat").ok
    m &= x <= 0
    assert m.solve(incremental=True, backend="sat").status == "unsat"
    m.close_incremental()


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("value", [2, 3])
def test_msb_of_deferred_product_preserves_value_definition(incremental, value):
    m = Model()
    m.set_integer_binary_threshold(None)
    x, y = m.int("x", 0, 3), m.int("y", 0, 3)
    m &= x == value
    m &= y == 3
    if incremental:
        assert m.solve(incremental=True, backend="sat").ok
    z = m.product(x, y)
    with m.physical_inspection():
        view = z._get_binary_view()
    assert view[-1] == (z >= 8).id
    # Deliberately use only the shared high bit, not any private bit.
    m &= m._dimacs_to_lit(view[-1])
    try:
        result = m.solve(incremental=incremental, backend="sat")
        assert result.ok == (value == 3)
        if result.ok:
            assert result[z] == value * 3
    finally:
        if incremental:
            m.close_incremental()

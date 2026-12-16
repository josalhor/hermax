import itertools
import operator
import random

import pytest

from hermax.internal.pb_normalize import reduce_count_bound


@pytest.mark.parametrize("op", ["<=", ">=", "=="])
def test_signed_rank_reduction_matches_arithmetic(op):
    rng = random.Random(7801)
    compare = {"<=": operator.le, ">=": operator.ge, "==": operator.eq}[op]
    for _ in range(400):
        widths = [rng.randrange(5) for _ in range(rng.randrange(1, 5))]
        scale = rng.randrange(1, 8)
        coeffs = [rng.choice([-3, -2, -1, 1, 2, 3]) * scale for _ in widths]
        bound = rng.randrange(-40, 41)
        result = reduce_count_bound(widths, coeffs, op, bound)
        oriented, upper = result.oriented(op)
        for ranks in itertools.product(*(range(w + 1) for w in widths)):
            expected = compare(sum(c * r for c, r in zip(coeffs, ranks)), bound)
            if result.positive.truth is not None:
                assert result.positive.truth == expected
                continue
            assert (
                compare(sum(c * r for c, r in zip(result.coefficients, ranks)), result.bound)
                == expected
            )
            positive = sum(
                abs(c) * (r if c > 0 else w - r)
                for c, r, w in zip(result.coefficients, ranks, widths)
            )
            assert compare(positive, result.positive.bound) == expected
            val = sum(abs(c) * (r if c > 0 else w - r) for c, r, w in zip(oriented, ranks, widths))
            if op == "==":
                assert (val == upper) == expected
            else:
                assert (val <= upper) == expected
            if op == "==":
                rev, lim = result.oriented(">=")
                val = sum(abs(c) * (r if c > 0 else w - r) for c, r, w in zip(rev, ranks, widths))
                assert (val == lim) == expected


def test_signed_count_uses_existing_pb_lattice():
    result = reduce_count_bound([4, 3, 2], [-6, 9, -3], ">=", -7)
    assert result.coefficients == (-2, 3, -1)
    assert result.bound == -2
    assert result.positive.weights == (2, 3, 1)
    assert result.positive.total == 19
    assert result.positive.bound == 8
    assert result.oriented(">=") == ((2, -3, 1), 11)
    assert reduce_count_bound([4, 3], [6, -9], "==", 1).positive.truth is False


def test_count_reduction_rejects_mismatched_rank_inputs():
    with pytest.raises(ValueError):
        reduce_count_bound([1, 2], [1], "<=", 0)
    with pytest.raises(ValueError):
        reduce_count_bound([1], [0], "<=", 0)


def test_binary_primary_count_bypasses_order_reduction(monkeypatch):
    from hermax.model import Model
    from hermax.model.integer import sum as sums

    m = Model()
    m.set_integer_binary_threshold(2)
    x, y = m.int("x", 0, 15), m.int("y", 0, 15)
    assert x._binary_primary and y._binary_primary

    def unexpected(*args, **kwargs):
        raise AssertionError("Binary-primary arithmetic does not use order planning")

    monkeypatch.setattr(sums, "reduce_count_bound", unexpected)
    with m.physical_inspection():
        rows = sums.compile_sum(m, [(x, 1), (y, -1)], -4, "<=")
    m &= rows
    m &= x == 8
    m &= y == 2
    assert m.solve().status == "unsat"

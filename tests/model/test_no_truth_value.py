"""Python syntax that would silently change the model must raise instead."""

import pytest

from hermax.model import Model


@pytest.mark.parametrize(
    "build",
    [
        lambda x, y, p, q: 2 <= x <= 4,
        lambda x, y, p, q: 2 <= x + y <= 4,
        lambda x, y, p, q: (x >= 2) and (x <= 4),
        lambda x, y, p, q: (x == 1) or (x == 3),
        lambda x, y, p, q: (2 * x + y <= 5) and (x >= 1),
        lambda x, y, p, q: not (x == 1),
        lambda x, y, p, q: not (p | q),
        lambda x, y, p, q: x in [1, 3],
        lambda x, y, p, q: all([x >= 1, y >= 1]),
        lambda x, y, p, q: any([x == y, p]),
        lambda x, y, p, q: p and q,
        lambda x, y, p, q: not x,
        lambda x, y, p, q: not (x + y),
        lambda x, y, p, q: p | q if p else q,
    ],
)
def test_python_truth_tests_raise(build):
    m = Model()
    with pytest.raises(TypeError, match="no truth value"):
        build(m.int("x", 0, 5), m.int("y", 0, 5), m.bool("p"), m.bool("q"))


@pytest.mark.parametrize(
    "build",
    [
        lambda m, n: m.bool_vector(n, 2),
        lambda m, n: m.enum_vector(n, 2, ["a", "b"]),
        lambda m, n: m.int_set_vector(n, 2, lb=0, ub=1),
        lambda m, n: m.int_matrix(n, 2, 2, 0, 1),
        lambda m, n: m.bool_matrix(n, 2, 2),
        lambda m, n: m.int_dict(n, ["a", "b"], 0, 1),
        lambda m, n: m.bool_dict(n, ["a", "b"]),
        lambda m, n: m.interval(n, start=0, duration=1, end=3),
    ],
)
def test_container_comparisons_raise(build):
    m = Model()
    left, right = build(m, "left"), build(m, "right")
    with pytest.raises(TypeError, match="compare its items"):
        left == right
    with pytest.raises(TypeError, match="compare its items"):
        left != right
    assert len({left, right}) == 2


@pytest.mark.parametrize(
    "build,values",
    [
        (lambda x: (x >= 2) & (x <= 4), {2, 3, 4}),
        (lambda x: x.in_range(2, 4), {2, 3, 4}),
        (lambda x: (x == 1) | (x == 3), {1, 3}),
        (lambda x: x.is_in([1, 3]), {1, 3}),
        (lambda x: ~(x == 1), {0, 2, 3, 4, 5}),
    ],
)
def test_suggested_replacements(build, values):
    found = set()
    for value in range(6):
        m = Model()
        x = m.int("x", 0, 5)
        m &= build(x)
        m &= x == value
        if m.solve().status != "unsat":
            found.add(value)
    assert found == values

"""Accumulating integer expressions stays immutable, exact and cheap."""

import pytest

from hermax.model import Model
from hermax.model.expressions import PBExpr


def test_accumulation_does_not_mutate_operands():
    model = Model()
    x, y, z = (model.int(name, 0, 5) for name in "xyz")
    first = x + 2 * y
    alias = first
    first += z
    first -= 3 * x
    assert [c for c, _ in alias.int_terms] == [1, 2]
    assert [c for c, _ in first.int_terms] == [1, 2, 1, -3]
    model &= x == 2
    model &= y == 3
    model &= z == 4
    result = model.solve()
    assert result[alias] == 8 and result[first] == 6


def test_sum_does_not_rescan_accumulated_integer_terms(monkeypatch):
    model = Model()
    values = [model.int(f"x{i}", 0, 3) for i in range(200)]
    seen = []
    build = PBExpr._from_terms_trusted.__func__

    def spy(cls, *args, int_terms=None, **kwargs):
        seen.append(len(int_terms or ()))
        return build(cls, *args, int_terms=int_terms, **kwargs)

    monkeypatch.setattr(PBExpr, "_from_terms_trusted", classmethod(spy))
    assert len(sum(values).int_terms) == 200
    assert max(seen) <= 1


@pytest.mark.parametrize("raw", [[1, -1], [1, 1], [0]])
def test_invalid_raw_assignments_are_still_rejected(raw):
    model = Model()
    model.bool("a")
    with pytest.raises(ValueError):
        model.decode_model(raw)


@pytest.mark.parametrize("raw", [[True], [1.0], ["1"]])
def test_non_integer_raw_assignments_are_still_rejected(raw):
    model = Model()
    model.bool("a")
    with pytest.raises(TypeError):
        model.decode_model(raw)

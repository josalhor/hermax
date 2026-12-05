"""Automatic BDD trials must preserve the exact selected formula."""

import pytest

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType


@pytest.mark.parametrize("encoding", [EncType.best, EncType.bounded])
@pytest.mark.parametrize("method", ["leq", "geq", "equals"])
@pytest.mark.parametrize("offset", [0, 999999, 2147483000])
def test_bdd_trial_namespace_and_emission(encoding, method, offset):
    weights = [3, 5, 7, 11, 13, 17]
    lits = [1, -2, 3, 4, -5, 6]
    guards = [7, -8]
    encode = getattr(PBEnc, method)
    expected = encode(lits, weights, bound=23, top_id=8, conditionals=guards, encoding=EncType.bdd)

    def shift(lit):
        return (abs(lit) + offset) * (1 if lit > 0 else -1)

    actual = encode(
        [shift(lit) for lit in lits],
        weights,
        bound=23,
        top_id=8 + offset,
        conditionals=[shift(lit) for lit in guards],
        encoding=encoding,
    )
    assert actual.nv == expected.nv + offset
    assert list(actual.clauses) == [tuple(shift(lit) for lit in c) for c in expected.clauses]

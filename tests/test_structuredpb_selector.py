from __future__ import annotations
import unittest

from tests.pbamo_test_utils import assert_encoding_matches_oracle_and_baseline


def test_pbamo_best_uses_propagation_weighted_tree(pbamo_module) -> None:
    assert (
        pbamo_module.choose_encoding([1, 2, 3], [5, 7, 9], [[1, 2], [3]], 20)
        == pbamo_module.EncType.mdd
    )
    assert (
        pbamo_module.choose_encoding([1, 2, 3], [5, 70, 9], [[1, 2], [3]], 10)
        == pbamo_module.EncType.mdd
    )
    assert (
        pbamo_module.choose_encoding(
            list(range(1, 30)),
            [100] * 29,
            [[1, 2], *[[i] for i in range(3, 30)]],
            1000,
        )
        == pbamo_module.EncType.rggt
    )


def test_pbamo_available_encoders_include_new_ones(pbamo_module) -> None:
    names = set(pbamo_module.available_encoders())
    assert {"best", "mdd", "gswc", "ggpw", "glpw", "gmto", "rggt"} <= names


def test_pbamo_best_smoke_matches_baseline(
    pbamo_module, pb_baseline, card_baseline, sat_solver_name: str
) -> None:
    assert_encoding_matches_oracle_and_baseline(
        pbamo_module=pbamo_module,
        pb_baseline=pb_baseline,
        card_baseline=card_baseline,
        sat_solver_name=sat_solver_name,
        encoding_name="best",
        lits=[1, 2, 3, 4],
        weights=[2, 9, 3, 7],
        groups=[[1, 2], [3], [4]],
        bound=10,
    )

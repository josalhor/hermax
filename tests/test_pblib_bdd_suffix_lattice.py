"""Suffix congruences must avoid constructing unreachable equality states."""

import itertools
import sys

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType
from tests.isolated_runner import run_isolated


@pytest.mark.parametrize("residue", [0, 1, 2, 5, 10])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("encoding", [EncType.bdd, EncType.best, EncType.bounded])
def test_suffix_congruence_preserves_feasible_residues(residue, sign, encoding):
    weights = [23, 11, 11, 11, 11, 11]
    lits = [sign, 2, -3, 4, -5, 6]
    bound = 33 + residue
    guards = [7, -8]
    cnf = PBEnc.equals(lits, weights, bound=bound, encoding=encoding, top_id=8, conditionals=guards)
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product((False, True), repeat=len(lits)):
            assignment = [lit if value else -lit for lit, value in zip(lits, values)]
            total = sum(w for w, value in zip(weights, values) if value)
            assert solver.solve(assumptions=assignment + guards) == (total == bound)
            assert solver.solve(assumptions=assignment + [-7, -8])


def _probe_large_unreachable_equality():
    if sys.platform.startswith("linux"):
        import resource

        cap = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    n = 10000
    g = 1000003
    cnf = PBEnc.equals(
        range(1, n + 1),
        [g + 1] + [g] * (n - 1),
        bound=(n // 2) * g + g // 2,
        encoding=EncType.bdd,
    )
    assert list(cnf.clauses) == [()]
    assert cnf.nv == n


def test_large_unreachable_equality_does_not_expand_quadratic_state_space():
    run_isolated(_probe_large_unreachable_equality, timeout=8)

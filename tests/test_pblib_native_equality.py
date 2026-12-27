"""One two-directional binary-merge circuit encodes weighted equalities."""

import random
import time

import pytest
from pysat.solvers import Solver

from hermax.encoder._packed import PBEnc
from hermax.encoder.pb_enc import EncType
from tests.isolated_runner import run_isolated


def _encode(method, weights, bound, conditionals=(), signs=None):
    n = len(weights)
    lits = [i * s for i, s in zip(range(1, n + 1), signs or [1] * n)]
    return getattr(PBEnc, method)(
        lits,
        weights,
        bound=bound,
        top_id=n + 2,
        conditionals=list(conditionals),
        encoding=EncType.binmerge,
    )


@pytest.mark.parametrize("guarded", [False, True])
def test_every_bound_violation_propagates(guarded):
    rng = random.Random(4)
    violations = 0
    for _ in range(60):
        n = rng.randint(4, 25)
        weights = [rng.randint(1, rng.choice([5, 60, 900])) for _ in range(n)]
        signs = [rng.choice((1, -1)) for _ in range(n)]
        bound = sum(w for w in weights if rng.random() < 0.5)
        guards = [n + 1, -(n + 2)] if guarded else []
        cnf = _encode("equals", weights, bound, guards, signs)
        with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
            for _ in range(60):
                chance = rng.choice((0.1, 0.5, 0.9))
                values = {i: rng.random() < chance for i in range(n) if rng.random() < 0.8}
                low = sum(weights[i] for i, v in values.items() if v)
                high = sum(weights) - sum(weights[i] for i, v in values.items() if not v)
                if low <= bound <= high:
                    continue
                violations += 1
                fixed = [(i + 1) * signs[i] * (1 if v else -1) for i, v in values.items()]
                assert not solver.propagate(assumptions=fixed + guards)[0]
                if guarded:
                    assert solver.solve(assumptions=fixed + [-guards[0]])
    assert violations > 500


def test_parity_conflict_propagates():
    # Only the unit weight is odd, so an odd bound forces it.
    weights = [2, 4, 6, 8, 10, 12, 1]
    cnf = _encode("equals", weights, 21)
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        assert not solver.propagate(assumptions=[-7])[0]


def test_native_equality_shares_auxiliaries():
    rng = random.Random(6)
    weights = [rng.randint(1, 200) for _ in range(40)]
    bound = sum(weights) // 2
    n = len(weights) + 2
    native = _encode("equals", weights, bound)
    halves = [_encode(method, weights, bound) for method in ("leq", "geq")]
    assert native.nv - n < 0.85 * sum(half.nv - n for half in halves)
    assert len(native.clauses) < 1.15 * sum(len(half.clauses) for half in halves)


def _print_encodings(order):
    weights = [1 + i * 37 % 101 for i in range(40)]
    out = {}
    for method in order:
        cnf = getattr(PBEnc, method)(
            list(range(1, 41)), weights, bound=sum(weights) // 2, top_id=40, encoding=EncType.binmerge
        )
        out[method] = [list(c) for c in cnf.clauses]
    print(sorted(out.items()))


def test_output_does_not_depend_on_earlier_calls():
    order = ["leq", "geq", "equals"]
    forward = run_isolated(_print_encodings, order, timeout=30)
    backward = run_isolated(_print_encodings, order[::-1], timeout=30)
    assert forward == backward


def _check_first_encoding_time():
    weights = [(1 + i % 7) << k for i in range(20) for k in range(4)]
    start = time.process_time()
    PBEnc.equals(list(range(1, 81)), weights, bound=200, top_id=80, encoding=EncType.binmerge)
    elapsed = time.process_time() - start
    assert elapsed < 0.25, elapsed


def test_first_automatic_encoding_does_not_build_trial_sorters():
    # Choosing sorter shapes once took a second in every new process.
    run_isolated(_check_first_encoding_time, timeout=30)

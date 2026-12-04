"""Scale-invariant routing and cancellation before GSWC construction."""

import itertools

import pytest
from pysat.solvers import Solver

from hermax.encoder import pbamo
from hermax.encoder._packed import PBAMOEnc as PackedPBAMOEnc
from hermax.internal import _pbamo


@pytest.mark.parametrize("factor", [1, 16, 128, 10**6])
@pytest.mark.parametrize("cap,expected", [(3596, "pbamo"), (3597, "pblib")])
def test_portfolio_uses_reduced_capacity(factor, cap, expected):
    lits = list(range(1, 13))
    groups = [[1, 2]] + [[i] for i in lits[2:]]
    weights = [factor] * 11 + [(cap - 10) * factor]
    assert pbamo.choose_portfolio(lits, weights, groups, 123 * factor) == expected


@pytest.mark.parametrize("factor", [1, 16, 128, 10**6])
@pytest.mark.parametrize("last,expected", [(26, "mdd"), (27, "ggpw")])
def test_native_reduced_mean_exact_boundary(factor, last, expected):
    lits = list(range(1, 65))
    weights = [14 * factor, 16 * factor] + [15 * factor] * 61 + [last * factor]
    groups = [[i] for i in lits]
    assert pbamo.choose_encoding(lits, weights, groups, 100 * factor + factor - 1) == expected


@pytest.mark.parametrize("backend", [pbamo.PBAMOEnc, PackedPBAMOEnc])
def test_auto_leq_scale_invariant_cnf(backend):
    lits = list(range(1, 65))
    groups = [lits[i : i + 2] for i in range(0, 64, 2)]
    weights = [1, 2] * 32
    base = backend.auto_leq(lits=lits, weights=weights, groups=groups, bound=12, top_id=80)
    for factor in (16, 128, 10**6):
        scaled = backend.auto_leq(
            lits=lits,
            weights=[factor * w for w in weights],
            groups=groups,
            bound=13 * factor - 1,
            top_id=80,
        )
        assert scaled.nv == base.nv
        assert list(map(tuple, scaled.clauses)) == list(map(tuple, base.clauses))


@pytest.mark.parametrize("emit_amo", [False, True])
def test_gswc_cancellation_preserves_original_amos(emit_amo):
    # Both polarities contribute a constant two. The remaining literals
    # are forced false. Their AMO facts must still be preserved.
    lits = [1, -1] + list(range(2, 27))
    weights = [2, 2] + [1] * 25
    groups = [[1], [-1], [2, 3]] + [[v] for v in range(4, 27)]
    assert pbamo.choose_encoding(lits, weights, groups, 2) == "gswc"
    args = (list(zip(lits, weights)), groups, 2, 30, "gswc", emit_amo)
    clauses, top = _pbamo.encode_leq(*args)
    assert top == 30
    assert {tuple(row) for row in clauses if len(row) == 1} == {(-v,) for v in range(2, 27)}
    assert len(clauses) == 25 + emit_amo
    packed, packed_top = _pbamo._encode_leq_packed(*args)
    assert packed_top == top
    assert list(map(tuple, packed)) == list(map(tuple, clauses))


@pytest.mark.parametrize("bound", [0, 1, 2, 3, 5, 8])
@pytest.mark.parametrize("emit_amo", [False, True])
def test_gswc_complementary_arithmetic_and_up(bound, emit_amo):
    # Unequal complements, a complementary AMO group, and an original
    # mutex involving a literal whose coefficient cancels.
    lits = [1, -1, 2, -2, -3, 4, 5]
    weights = [4, 1, 2, 2, 3, 1, 2]
    groups = [[1, -1, -3], [2, 4], [-2, 5]]
    amos = [[-a, -b] for g in groups for a, b in itertools.combinations(g, 2)]
    args = (list(zip(lits, weights)), groups, bound, 10)
    current, _ = _pbamo.encode_leq(*args, "gswc", emit_amo)
    old, _ = _pbamo.encode_leq(*args, "rggt", emit_amo)
    if not emit_amo:
        current += amos
        old += amos

    def closure(clauses, assumptions):
        known = set(assumptions)
        while True:
            size = len(known)
            for row in clauses:
                if any(l in known for l in row):
                    continue
                rest = [l for l in row if -l not in known]
                if not rest:
                    return None
                if len(rest) == 1:
                    known.add(rest[0])
            if len(known) == size:
                return {l for l in known if abs(l) <= 5}

    for values in itertools.product((-1, 0, 1), repeat=5):
        ass = [i * v for i, v in enumerate(values, 1) if v]
        before, after = closure(old, ass), closure(current, ass)
        assert after is None or (before is not None and before <= after)

    with Solver(bootstrap_with=current) as solver:
        for values in itertools.product((False, True), repeat=5):
            active = lambda lit: values[abs(lit) - 1] == (lit > 0)
            expected = sum(w for w, l in zip(weights, lits) if active(l)) <= bound
            expected &= all(sum(active(l) for l in g) <= 1 for g in groups)
            ass = [i if v else -i for i, v in enumerate(values, 1)]
            assert solver.solve(assumptions=ass) == expected

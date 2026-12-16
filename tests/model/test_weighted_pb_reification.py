import itertools
import pytest
from pysat.solvers import Solver
from hermax.model import Model
from hermax.encoder._packed import _ModelPBAMOEnc


def _up(clauses, assumptions):
    known = set(assumptions)
    while True:
        units = set()
        for row in clauses:
            if any(lit in known for lit in row):
                continue
            remaining = {lit for lit in row if -lit not in known}
            if not remaining:
                return None
            if len(remaining) == 1:
                units.update(remaining)
        if any(-lit in known or -lit in units for lit in units):
            return None
        if units <= known:
            return known
        known.update(units)


def test_weighted_reification_propagates_complete_assignment():
    m = Model()
    xs = [m.bool() for _ in range(5)]
    flag = m.bool()
    c = sum(w * x for w, x in zip((8, 2, 2, 5, 1), xs)) <= 2
    m &= c.iff(flag)
    cnf = m.to_cnf()
    for values in itertools.product((0, 1), repeat=5):
        want = sum(w * v for w, v in zip((8, 2, 2, 5, 1), values)) <= 2
        assigned = [x.id if v else -x.id for x, v in zip(xs, values)]
        result = _up(cnf.clauses, assigned)
        assert result is not None
        assert (flag.id if want else -flag.id) in result


def test_repeated_reification_reuses_predicate_and_definitions(monkeypatch):
    m = Model()
    xs = [m.bool() for _ in range(5)]
    flags = [m.bool() for _ in range(3)]
    gate = m.bool()
    expr = sum(w * x for w, x in zip((8, 2, 2, 5, 1), xs))
    original = _ModelPBAMOEnc._auto_leq_prepared
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(_ModelPBAMOEnc, "_auto_leq_prepared", record)
    before = m._top_id(), len(m._hard), len(m._pending_literal_defs)
    group = (expr <= 2).iff(flags[0])
    assert before == (m._top_id(), len(m._hard), len(m._pending_literal_defs))
    m &= group
    top = m._top_id()
    count = len(m._hard)
    m &= (expr > 2).iff(~flags[1])
    m &= (expr <= 2).only_if(gate).iff(flags[2])
    assert m._top_id() == top
    assert len(calls) == 2
    assert all(c["_conditions"] for c in calls)
    assert len(m._hard) - count == 5
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as sol:
        for v in itertools.product((0, 1), repeat=5):
            yes = sum(w * a for w, a in zip((8, 2, 2, 5, 1), v)) <= 2
            for g in (False, True):
                assumptions = [x.id if b else -x.id for x, b in zip(xs, v)] + [
                    gate.id if g else -gate.id
                ]
                expected = [yes, yes, yes or not g]
                wanted = [f.id if b else -f.id for f, b in zip(flags, expected)]
                assert sol.solve(assumptions=assumptions + wanted)
                assert all(not sol.solve(assumptions=assumptions + [-f]) for f in wanted)


def test_overlapping_guard_keeps_existing_encoding(monkeypatch):
    m = Model()
    a, b, c, f = [m.bool() for _ in range(4)]
    original = _ModelPBAMOEnc._auto_leq_prepared

    def check(*args, **kwargs):
        assert not kwargs.get("_conditions")
        return original(*args, **kwargs)

    monkeypatch.setattr(_ModelPBAMOEnc, "_auto_leq_prepared", check)
    m &= (3 * a + 4 * b + 8 * c <= 5).only_if(a).iff(f)
    assert not m._pending_literal_defs


def test_weighted_predicate_construction_failure_is_not_cached(monkeypatch):
    m = Model()
    a, b, c, d, f = [m.bool() for _ in range(5)]
    expr = 3 * a + 4 * b + 5 * c + 8 * d <= 7
    original = _ModelPBAMOEnc._auto_leq_prepared
    calls = 0

    def fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise MemoryError("injected")
        return original(*args, **kwargs)

    monkeypatch.setattr(_ModelPBAMOEnc, "_auto_leq_prepared", fail)
    group = expr.iff(f)
    with pytest.raises(MemoryError):
        m.__iand__(group)
    assert not m._pending_literal_defs
    assert not m._hard
    assert not m._canonical_internal_lits
    monkeypatch.setattr(_ModelPBAMOEnc, "_auto_leq_prepared", original)
    m &= group
    assert m.solve(assumptions=[~a, ~b, ~c, ~d, ~f]).status == "unsat"


def test_reified_comparison_can_be_disabled_as_a_whole():
    m = Model()
    a, b, c, d, f, g = [m.bool() for _ in range(6)]
    m &= (3 * a + 4 * b + 5 * c + 8 * d <= 7).iff(f).only_if(g)
    cnf = m.to_cnf()
    with Solver(name="g4", bootstrap_with=cnf.clauses) as sol:
        for v in itertools.product((0, 1), repeat=6):
            expected = not v[-1] or bool(v[-2]) == (
                sum(w * x for w, x in zip((3, 4, 5, 8), v)) <= 7
            )
            assert (
                sol.solve(assumptions=[x.id if b else -x.id for x, b in zip((a, b, c, d, f, g), v)])
                == expected
            )

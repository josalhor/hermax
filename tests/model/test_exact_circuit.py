import itertools
from pysat.solvers import Solver
from hermax.model import Model
from hermax.model.compilation.circuit import ExactCircuit
from hermax.model.compilation.counting import count_thresholds
from hermax.model.compilation import counting as _counting


def test_local_and_shared_circuits_have_same_exact_truth():
    for shared in (False, True):
        m = Model()
        a, b, c = [m.bool() for _ in range(3)]
        with ExactCircuit(m, shared=shared) as circuit:
            o = circuit.or_many([~a, b, c])
            v = circuit.and2(a, o)
            if shared:
                assert circuit.and2(o, a).id == v.id
                assert not circuit.clauses
            else:
                assert len(circuit.clauses) == 7
        if shared:
            assert len({id(group) for group in m._pending_literal_defs.values()}) == 1
        m._hard.extend(circuit.clauses)
        with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
            for av, bv, cv in itertools.product((False, True), repeat=3):
                ass = [lit.id if val else -lit.id for lit, val in zip((a, b, c), (av, bv, cv))]
                expected = av and (not av or bv or cv)
                assert solver.solve(assumptions=ass + [v.id if expected else -v.id])
                assert not solver.solve(assumptions=ass + [-v.id if expected else v.id])


def test_count_outputs_are_cached_without_new_predicate(monkeypatch):
    m = Model()
    bits = [m.bool() for _ in range(8)]
    clauses, outputs = count_thresholds(m, bits, [1, 2], shared=True)
    top = m._top_id()
    assert not clauses

    def unexpected(*args, **kwargs):
        raise AssertionError("Identical output request should not rebuild the network")

    monkeypatch.setattr(_counting, "_build_thresholds", unexpected)
    again, signals = count_thresholds(m, bits, [2, 1], shared=True)
    assert not again
    assert all(outputs[k] is signals[k] for k in outputs)
    assert m._top_id() == top
    signals.clear()
    assert count_thresholds(m, bits, [1, 2], shared=True)[1]


def test_cross_consumer_reuses_count_and_local_compilation_is_exact():
    m = Model()
    bits = [m.bool() for _ in range(6)]
    x, y = [m.int(name, 0, 1) for name in ("x", "y")]
    f, g = m.bool(), m.bool()
    c = sum(bits)
    m &= (c == 1).iff(f)
    m &= (x == c).only_if(g)
    top = m._top_id()
    m &= (y == c).only_if(g)
    assert m._top_id() == top
    raw = (y == c).clauses()
    # This specific local counter compilation needs no external definitions.
    # Inspect its rows explicitly to test the encoder, not a public CNF export.
    with Solver(name="g4", bootstrap_with=list(raw.iter_enforcement_dimacs())) as solver:
        for bs in itertools.product((False, True), repeat=6):
            ass = [lit.id if v else -lit.id for lit, v in zip(bits, bs)]
            for value in (0, 1):
                ass2 = ass + [m._lit_to_dimacs(y >= 1) if value else -m._lit_to_dimacs(y >= 1)]
                assert solver.solve(assumptions=ass2) == (sum(bs) == value)


def test_failed_output_request_is_not_cached(monkeypatch):
    m = Model()
    bits = [m.bool() for _ in range(6)]
    original = _counting._build_thresholds

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise MemoryError("injected")

    monkeypatch.setattr(_counting, "_build_thresholds", fail)
    import pytest

    with pytest.raises(MemoryError):
        count_thresholds(m, bits, [1, 2], shared=True)
    assert not m._operation_cache._results
    # Staged definitions are not published if construction fails.
    assert not m._pending_literal_defs
    assert not m._canonical_internal_lits
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        for bs in itertools.product((False, True), repeat=6):
            assert solver.solve(assumptions=[l.id if b else -l.id for l, b in zip(bits, bs)])
    monkeypatch.setattr(_counting, "_build_thresholds", original)
    assert count_thresholds(m, bits, [1, 2], shared=True)[1]


def test_failed_definition_publication_rolls_back(monkeypatch):
    import pytest

    m = Model()
    bits = [m.bool() for _ in range(6)]
    original = Model._register_literal_definition
    calls = 0

    def fail(model, lit, group):
        nonlocal calls
        calls += 1
        original(model, lit, group)
        if calls == 2:
            raise MemoryError("injected publication failure")

    monkeypatch.setattr(Model, "_register_literal_definition", fail)
    with pytest.raises(MemoryError):
        count_thresholds(m, bits, [1, 2], shared=True)
    assert not m._pending_literal_defs
    assert not m._canonical_internal_lits
    assert not m._hard
    monkeypatch.setattr(Model, "_register_literal_definition", original)
    assert count_thresholds(m, bits, [1, 2], shared=True)[1]


def test_exact_gate_reused_by_nonlinear_global_and_counting_consumers():
    from hermax.model.globals.common import _and_indicator
    from hermax.model.globals.nonlinear import _and

    m = Model()
    a, b = m.bool(), m.bool()
    result = _and_indicator(m, a, b)
    top = m._top_id()
    assert _and(m, b.id, a.id) is result
    assert _and(m, a.id, -a.id) is None
    with ExactCircuit(m, shared=True) as circuit:
        assert circuit.second(a, False, b, False) is result
    assert m._top_id() == top
    assert len(m._pending_literal_defs) == 1
    assert not m._operation_cache._results


def test_output_cache_does_not_change_selected_encoder(monkeypatch):
    from functools import wraps
    from hermax.model.compilation.encoders import _EncoderDispatch as E
    from hermax.encoder._packed import _ModelPBAMOEnc
    import hermax.model.compilation.encoders as encoders

    def trace(force_local):
        routes = []
        with monkeypatch.context() as patch:
            for name in (
                "_try_unary_adder_eq_fastpath",
                "_try_int_equals_unit_bool_sum_fastpath",
                "_try_mixed_int_boolsum_bigm_fastpath",
                "_try_reify_cardinality",
                "_try_reify_weighted",
                "compile_affine_sum",
            ):
                original = getattr(E, name)

                def wrapper(original, name):
                    @wraps(original)
                    def wrapped(*args, **kwargs):
                        result = original(*args, **kwargs)
                        if result is not None:
                            routes.append(name)
                        return result

                    return wrapped

                patch.setattr(E, name, staticmethod(wrapper(original, name)))
            for name in ("auto_leq", "auto_eq"):
                original = getattr(_ModelPBAMOEnc, name)

                def wrapper(original, name):
                    @wraps(original)
                    def wrapped(*args, **kwargs):
                        routes.append(name)
                        return original(*args, **kwargs)

                    return wrapped

                patch.setattr(_ModelPBAMOEnc, name, staticmethod(wrapper(original, name)))
            if force_local:
                for name in ("count_thresholds", "merge_thresholds"):
                    original = getattr(encoders, name)

                    def local(original):
                        def build(*args, **kwargs):
                            kwargs["shared"] = False
                            return original(*args, **kwargs)

                        return build

                    patch.setattr(encoders, name, local(original))
            m = Model()
            m.set_integer_binary_threshold(None)
            bits = [m.bool() for _ in range(8)]
            x, y = [m.int(name, 0, 3) for name in ("x", "y")]
            f, g, h = [m.bool() for _ in range(3)]
            count = sum(bits)
            m &= (count == 1).iff(f)
            m &= x == count
            m &= y <= count
            m &= x + count <= 2 + 2 * g
            m &= (count <= 1).iff(h)
            # Later structural information and ordinary PB fallback.
            m &= bits[0] + bits[1] + bits[2] == 1
            m &= sum((i + 2) * b for i, b in enumerate(bits)) <= 15
            m &= (count == 3).iff(m.bool())
            m.to_cnf()
        return routes

    shared, local = trace(False), trace(True)
    assert shared == local
    assert "_try_reify_cardinality" in shared
    assert "_try_int_equals_unit_bool_sum_fastpath" in shared
    assert "auto_leq" in shared


def test_packed_gate_rows_preserve_exact_signed_outputs_and_ladders():
    from hermax.model import Clause

    for shared in (False, True):
        m = Model()
        a, b, c, d = [m.bool() for _ in range(4)]
        m &= ~b | a
        m &= ~d | c
        with ExactCircuit(m, shared=shared) as circuit:
            x = circuit.and2(~a, d)
            y = circuit.or_many([b, ~c, d, b, False])
            z = circuit.second(a, b, c, d)
        expected_rows = [
            (-x.id, -a.id),
            (-x.id, d.id),
            (x.id, a.id, -d.id),
            (-b.id, y.id),
            (c.id, y.id),
            (-d.id, y.id),
            (b.id, -c.id, d.id, -y.id),
            (-b.id, z.id),
            (-d.id, z.id),
            (-a.id, -c.id, z.id),
            (-z.id, a.id, d.id),
            (-z.id, b.id, c.id),
        ]
        if shared:
            group = m._pending_literal_defs[x.id]
            assert m._pending_literal_defs[y.id] is group
            assert m._pending_literal_defs[z.id] is group
            assert list(group.iter_enforcement_dimacs()) == expected_rows
        else:
            assert all(isinstance(row, Clause) for row in circuit.clauses)
            assert [tuple(row.dimacs) for row in circuit.clauses] == expected_rows
            m._hard.extend(circuit.clauses)

        with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
            for av, bv, cv, dv in itertools.product((False, True), repeat=4):
                if (bv and not av) or (dv and not cv):
                    continue
                fixed = [lit.id if v else -lit.id for lit, v in zip((a, b, c, d), (av, bv, cv, dv))]
                truth = (not av and dv, bv or not cv or dv, bv or dv or av and cv)
                outputs = [lit.id if v else -lit.id for lit, v in zip((x, y, z), truth)]
                assert solver.solve(assumptions=fixed + outputs)
                for out in outputs:
                    assert not solver.solve(assumptions=fixed + [-out])


def test_dual_exact_gates_share_one_signed_definition_in_both_orders():
    for or_first in (False, True):
        for separate in (False, True):
            m = Model()
            a, b = m.bool(), m.bool()
            builders = (lambda c: c.or2(~a, ~b), lambda c: c.and2(a, b))
            if not or_first:
                builders = builders[::-1]
            with ExactCircuit(m, shared=True) as circuit:
                first = builders[0](circuit)
                if not separate:
                    second = builders[1](circuit)
            if separate:
                with ExactCircuit(m, shared=True) as circuit:
                    second = builders[1](circuit)
            assert first is ~second
            assert len(m._pending_literal_defs) == 1
            assert len(m.to_cnf().clauses) == 3

            conjunction = second if or_first else first
            with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
                for av, bv in itertools.product((False, True), repeat=2):
                    fixed = [a.id if av else -a.id, b.id if bv else -b.id]
                    out = m._lit_to_dimacs(conjunction)
                    wanted = out if av and bv else -out
                    assert solver.solve(assumptions=fixed + [wanted])
                    assert not solver.solve(assumptions=fixed + [-wanted])


def test_opposite_count_reifications_remain_exact_under_guard():
    m = Model()
    bits = [m.bool() for _ in range(6)]
    f, g, guard = [m.bool() for _ in range(3)]
    m &= (sum(bits) == 1).iff(f)
    m &= (sum(~b for b in bits) == 1).iff(g).only_if(guard)
    with Solver(name="g4", bootstrap_with=m.to_cnf().clauses) as solver:
        for values in itertools.product((False, True), repeat=6):
            fixed = [bit.id if v else -bit.id for bit, v in zip(bits, values)]
            for fv, gv, enabled in itertools.product((False, True), repeat=3):
                ass = [lit.id if v else -lit.id for lit, v in zip((f, g, guard), (fv, gv, enabled))]
                expected = fv == (sum(values) == 1) and (not enabled or gv == (sum(values) == 5))
                assert solver.solve(assumptions=fixed + ass) == expected

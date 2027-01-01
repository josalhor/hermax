"""Regression tests for the internal adaptive table compiler."""

import itertools
import random

import pytest
from pysat.solvers import Solver

from hermax.model import IntVar, Model
from hermax.model.globals import table as _table, table_mdd as _table_mdd


def _parity_rows(width):
    return [(*row, sum(row) % 2) for row in itertools.product((0, 1), repeat=width - 1)]


def test_large_structured_table_uses_fewer_clauses_and_selectors():
    m = Model()
    xs = m.int_vector("x", 10, 0, 1)
    rows = _parity_rows(len(xs))
    top = m._top_id()
    before = len(m._hard), len(m._pending_literal_defs)
    condition = m.table(xs, allowed=iter(rows))
    assert m._top_id() == top
    assert (len(m._hard), len(m._pending_literal_defs)) == before
    m &= condition
    cnf = m.to_cnf()
    assert m._top_id() - top <= len(rows) // 2
    assert len(cnf.clauses) <= (len(rows) * len(xs) + 1) // 2


def test_negative_table_merges_full_domain_columns_without_selectors():
    m = Model()
    xs = m.int_vector("x", 12, 0, 1)
    flag = m.bool("flag")
    rows = [(bit, bit, *tail) for bit in (0, 1) for tail in itertools.product((0, 1), repeat=10)]
    m.compile()  # Measure the table encoding, not primary domains.
    top = m._top_id()
    m &= m.table(xs, allowed=iter(rows)).implies(flag)
    cnf = m.to_cnf()
    assert m._top_id() == top
    assert len(cnf.clauses) == 2


@pytest.mark.parametrize("missing", [False, True])
def test_full_domain_or_single_missing_row(missing):
    m = Model()
    xs = m.int_vector("x", 9, 0, 1)
    rows = list(itertools.product((0, 1), repeat=len(xs)))
    if missing:
        rows.pop(173)
    m.compile()  # Measure the table encoding, not primary domains.
    top = m._top_id()
    m &= m.table(xs, allowed=rows)
    m.compile()
    assert m._top_id() == top
    assert len(m.to_cnf().clauses) == int(missing)


def test_random_table_keeps_direct_selector_encoding():
    m = Model()
    xs = m.int_vector("x", 24, 0, 1)
    rng = random.Random(215)
    rows = list(dict.fromkeys(tuple(rng.randrange(2) for _ in xs) for _ in range(256)))
    m.compile()  # Measure the table encoding, not primary domains.
    top = m._top_id()
    m &= m.table(xs, allowed=rows)
    cnf = m.to_cnf()
    assert m._top_id() - top == len(rows)
    # One support per column value, after the rows and their disjunction.
    assert len(cnf.clauses) == len(rows) * len(xs) + 1 + 2 * len(xs)


@pytest.mark.parametrize("kind", ["mdd", "cubes", "one_hole", "mixed", "aliases"])
@pytest.mark.parametrize("mode", ["post", "negative", "iff", "guarded", "negative_first"])
def test_adaptive_table_truth_and_deferred_compilation(kind, mode):
    m = Model()
    if kind == "mixed":
        x = m.int("x", -1, 1)
        e = m.enum("e", ["a", "b"], nullable=True)
        b = m.bool_vector("b", 7)
        variables = [x, e, *b]
        items = [x, e, ~b[0], *b[1:]]
        domains = [(-1, 0, 1), ("a", "b", None)] + [(False, True)] * 7

        def row(values):
            return (*values[:2], not values[2], *values[3:])

        def allowed(values):
            return (values[0] + ("a" == values[1]) + sum(values[2:])) % 2 == 0
    else:
        variables = list(m.int_vector("x", 9, 0, 1))
        domains = [(0, 1)] * len(variables)
        items = variables if kind != "aliases" else [*variables, variables[0]]

        def row(values):
            return (*values, values[0]) if kind == "aliases" else values

        def allowed(values):
            if kind == "cubes":
                return values[0] == values[1]
            if kind == "one_hole":
                return values != (1,) * len(items)
            return sum(values) % 2 == 0

    rows = [row(values) for values in itertools.product(*domains) if allowed(row(values))]
    truth = set(rows)
    # A contradictory repeated-column row is semantically impossible.
    if kind == "aliases":
        rows += [(0,) * len(variables) + (1,)]
    rows += rows[:2]
    rng = random.Random(16)
    rng.shuffle(rows)
    flag, guard = m.bool("flag"), m.bool("guard")
    before = m._top_id(), len(m._hard), len(m._pending_literal_defs)
    condition = m.table(items, allowed=iter(rows))
    rows.clear()
    assert before == (m._top_id(), len(m._hard), len(m._pending_literal_defs))
    if mode == "post":
        m &= condition
    elif mode == "negative":
        m &= condition.implies(flag)
        m &= ~flag
    elif mode == "iff":
        m &= condition.iff(flag)
    elif mode == "guarded":
        m &= condition.only_if(guard).iff(flag)
    else:
        m &= condition.implies(guard)
        m &= condition.iff(flag)
    # Use public symbolic equality predicates for integer columns. The
    # private table atom builder intentionally selects a physical encoding.
    atoms = [
        [v == value if isinstance(v, IntVar) else _table._value_atom(v, value) for value in domain]
        for v, domain in zip(variables, domains)
    ]
    # Ensure atom definitions also exist when the encoder removed a column.
    for column in atoms:
        for lit in column:
            m &= lit | ~lit
    with Solver(bootstrap_with=m.to_cnf().clauses) as solver:
        for indices in itertools.product(*(range(len(d)) for d in domains)):
            values = tuple(d[i] for d, i in zip(domains, indices))
            matches = row(values) in truth
            fixed = [m._lit_to_dimacs(a[i]) for a, i in zip(atoms, indices)]
            for f, g in itertools.product((False, True), repeat=2):
                expected = {
                    "post": matches,
                    "negative": not matches and not f,
                    "iff": matches == f,
                    "guarded": (not g or matches) == f,
                    "negative_first": (not matches or g) and matches == f,
                }[mode]
                assert (
                    solver.solve(
                        assumptions=[
                            *fixed,
                            flag.id if f else -flag.id,
                            guard.id if g else -guard.id,
                        ]
                    )
                    is expected
                )


def test_budget_rejection_preserves_ordered_direct_cnf(monkeypatch):
    def build():
        m = Model()
        xs = m.int_vector("x", 10, 0, 1)
        flag = m.bool("flag")
        rows = _parity_rows(len(xs))
        random.Random(42).shuffle(rows)
        m &= m.table(xs, allowed=rows).iff(flag)
        cnf = m.to_cnf()
        return m._top_id(), list(cnf.clauses)

    with monkeypatch.context() as patch:
        patch.setattr(_table_mdd, "_MAX_ARCS", 2)
        rejected = build()
    monkeypatch.setattr(_table, "_MIN_CELLS", 10**9)
    assert rejected == build()


@pytest.mark.parametrize("kind", ["repeated", "bool_view", "threshold", "enum_choice", "anchor"])
def test_known_aliases_and_anchors_bypass_compression(monkeypatch, kind):
    m = Model()
    xs = list(m.int_vector("x", 8, 0, 1))
    if kind == "repeated":
        items = [*xs, xs[0]]
        values = [range(2)] * len(items)
    elif kind == "bool_view":
        flag = m.bool("flag")
        items = [*xs, flag, m.as_int(~flag)]
        values = [range(2)] * len(items)
    elif kind == "threshold":
        with m.physical_inspection():
            threshold = xs[0]._value_literals()[0]
        items = [*xs, threshold]
        values = [range(2)] * len(items)
    elif kind == "enum_choice":
        e = m.enum("e", ["a", "b"], nullable=True)
        items = [*xs, e, e == "a"]
        values = [range(2)] * len(xs) + [["a", "b", None], range(2)]
    else:
        items = [*xs, m.int("anchor", 0, 255)]
        values = [range(2)] * len(xs)
    # Avoid the full-product shortcut so the test exercises eligibility.
    rows = (
        [(*row, i) for i, row in enumerate(itertools.product(*values))]
        if kind == "anchor"
        else [row for i, row in enumerate(itertools.product(*values)) if i % 3]
    )
    if kind != "anchor":
        assert not _table._independent_columns(_table._TableRows(m, items, rows))

    def unexpected(*args):
        pytest.fail("A specialized or aliased table attempted compression")

    monkeypatch.setattr(_table, "build_diagram", unexpected)
    m &= m.table(items, allowed=rows)
    assert m.solve().ok


def test_negative_only_parity_avoids_diagram_construction(monkeypatch):
    m = Model()
    xs = m.int_vector("x", 10, 0, 1)
    flag = m.bool("flag")
    rows = _parity_rows(len(xs))
    m.compile()  # Measure the table encoding, not primary domains.
    top = m._top_id()

    def unexpected(*args):
        pytest.fail("A negative-only parity table cannot merge full-domain columns")

    monkeypatch.setattr(_table, "build_diagram", unexpected)
    m &= m.table(xs, allowed=rows).implies(flag)
    m.compile()
    assert m._top_id() == top
    assert len(m.to_cnf().clauses) == len(rows)


@pytest.mark.parametrize("size,width", [(2, 10), (3, 7)])
def test_decision_diagram_cost_bounds_exact_circuit(size, width):
    from hermax.model.globals.table import _CircuitTable, _TableRows, _ValueAtoms
    from hermax.model.globals.table_mdd import build_diagram

    m = Model()
    xs = m.int_vector("x", width, 0, size - 1)
    rows = [(*row, sum(row) % size) for row in itertools.product(range(size), repeat=width - 1)]
    table = _TableRows(m, xs, rows)
    atoms = _ValueAtoms(table)
    # This unit test exercises native encoder cost, not symbolic intake.
    with m.physical_inspection():
        for i in range(width):
            for v in range(size):
                lit = atoms.get(i, v)
                m &= lit | ~lit
    before = len(m.to_cnf().clauses), m._top_id()
    diagram = build_diagram(table, sorted(table.rows))
    assert diagram is not None
    with m.physical_inspection():
        group = _CircuitTable(table, atoms, diagram).positive()
    m &= group
    assert len(m.to_cnf().clauses) - before[0] <= diagram.clauses + 1
    assert m._top_id() - before[1] <= diagram.variables


@pytest.mark.parametrize("threshold", [None, 2])
def test_constant_lookup_hard_enforcement_with_reverse_supports(threshold):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    i, j, result = m.int_vector("v", 3, -1, 2)
    entries = [[1, 2], [0, 1]]
    m &= m.nd_element(entries, [i, j]) == result
    for a, b, value in itertools.product(range(-1, 3), repeat=3):
        expected = 0 <= a < 2 and 0 <= b < 2 and entries[a][b] == value
        assert m.solve(assumptions=[i == a, j == b, result == value]).ok == expected


def test_direct_table_retries_after_partial_value_preparation(monkeypatch):
    model = Model()
    x = model.int("x", 0, 2)
    color = model.enum("color", ["red", "blue"])
    rows = _table._TableRows(model, [x, color], [(0, "red"), (2, "blue")])
    atoms = _table._ValueAtoms(rows)
    direct = _table._DirectTable(rows, atoms, None)
    dimacs = atoms.dimacs

    def fail_at_second_column(column, digit):
        if column == 1:
            raise RuntimeError("injected value preparation failure")
        return dimacs(column, digit)

    with monkeypatch.context() as patch:
        patch.setattr(atoms, "dimacs", fail_at_second_column)
        with model.physical_inspection():
            with pytest.raises(RuntimeError, match="injected value preparation failure"):
                direct._prepare()

    assert direct._dims is None
    with model.physical_inspection():
        direct._prepare()
        dims = direct._dims
        direct._prepare()
    assert direct._dims is dims
    assert [direct._row(row) for row in rows.rows] == [
        tuple(map(model._lit_to_dimacs, (x == 0, color == "red"))),
        tuple(map(model._lit_to_dimacs, (x == 2, color == "blue"))),
    ]


def test_compact_paths_preserve_depth_first_order_with_shared_suffix():
    node = _table_mdd._Node
    diagram = _table_mdd._Diagram(
        (
            None,
            None,
            node(3, ((0, 1), (2, 1))),
            node(1, ((5, 2),)),
            node(0, ((1, 3), (2, 2), (3, 1))),
        ),
        4,
        0,
        0,
        5,
        11,
    )
    assert diagram.compact_paths(20, 4) == [
        ((0, 1), (1, 5), (3, 0)),
        ((0, 1), (1, 5), (3, 2)),
        ((0, 2), (3, 0)),
        ((0, 2), (3, 2)),
        ((0, 3),),
    ]
    assert _table_mdd._Diagram((None, None), 1, 0, 0, 1, 0).compact_paths(2, 1) == [()]


def test_compact_paths_handles_long_chains_without_recursion():
    width = 16000
    nodes = (None, None) + tuple(
        _table_mdd._Node(width - i - 1, ((0, i + 1),)) for i in range(width)
    )
    diagram = _table_mdd._Diagram(nodes, width + 1, 0, 0, 1, width)
    assert diagram.compact_paths(4, width) == [tuple((i, 0) for i in range(width))]


def test_integer_table_fast_cells_preserve_validation_and_order():
    class CustomInt(int):
        pass

    m = Model()
    x, y = m.int("x", -2, 2), m.int("y", 3, 5)
    rows = [(-1, 4), (CustomInt(-2), CustomInt(5)), (9, 3), (-1, 4), (2, 3)]
    table = _table._TableRows(m, [x, y], rows)
    assert [
        tuple(c.decode(table.digit(code, i)) for i, c in enumerate(table.columns))
        for code in table.rows
    ] == [(-1, 4), (-2, 5), (2, 3)]
    for invalid in (True, 1.0, "1"):
        with pytest.raises(TypeError):
            _table._TableRows(m, [x, y], [(invalid, 4)])


@pytest.mark.parametrize("width,anchor", [(2, None), (3, None), (3, 0), (4, 2)])
def test_direct_table_emits_prepared_cells_without_row_decoding(monkeypatch, width, anchor):
    m = Model()
    xs = [m.int(f"x{i}", -1, 2) for i in range(width)]
    values = [tuple((i + j) % 4 - 1 for j in range(width)) for i in range(3)]
    table = _table._TableRows(m, xs, values)
    direct = _table._DirectTable(table, _table._ValueAtoms(table), anchor)
    with m.physical_inspection():
        direct._prepare()
        rows = [direct._row(code) for code in table.rows]
        if width == 2:
            expected = [tuple(row[i] for row in rows) for i in range(2)]
            expected += [(-a, b) for a, b in rows] + [(-b, a) for a, b in rows]
        else:
            selectors = (
                [row[anchor] for row in rows]
                if anchor is not None
                else list(range(m._top_id() + 1, m._top_id() + len(rows) + 1))
            )
            expected = [tuple(selectors)] + [
                (-s, a) for s, row in zip(selectors, rows) for i, a in enumerate(row) if i != anchor
            ]
            # Each column omits one value and lists each other value once.
            for i, x in enumerate(xs):
                (absent,) = {-1, 0, 1, 2} - {row[i] for row in values}
                expected.append(x.forbid_value(absent).dimacs)
                if i != anchor:
                    expected += [(-row[i], s) for s, row in zip(selectors, rows)]

        def reject(*args):
            raise AssertionError("decoded a prepared row again")

        monkeypatch.setattr(direct, "_row", reject)
        group = direct.positive()
    assert list(group._enforcement_rows()) == expected

"""Compact finite-domain tables and private, cost-based encoder selection."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Sequence

from hermax.internal._clause_storage import ClauseStorage
from ._circuit import ExactCircuit
from ._table_mdd import _Diagram, build_diagram
from .expressions import ClauseGroup, Literal, _PredicateLiteral, _ReifiableClauseGroup
from .variables import EnumVar, IntVar

if TYPE_CHECKING:
    from .core import Model

_TABLE_IMPOSSIBLE = object()
_MIN_CELLS = 512
_MIN_NEGATIVE_CELLS = 2048
_MAX_NEGATIVE_ROWS = 100_000
_BINARY_DIGITS = bytes.maketrans(b"\x00\x01", b"01")


@dataclass(frozen=True)
class _Column:
    lower: int
    size: int
    shift: int
    mask: int
    labels: tuple | None
    indices: dict | None

    def encode(self, value) -> int:
        return int(value) - self.lower if self.indices is None else self.indices[value]

    def decode(self, digit: int):
        return digit + self.lower if self.labels is None else self.labels[digit]


class _TableRows:
    """Snapshot and deduplicate packed integers in encounter order.

    Codes store offsets within domains; packing does not realize predicates.
    """

    def __init__(self, model: Model, items: Sequence, allowed: Iterable[Sequence]):
        self.model = model
        self.items = tuple(items)
        self.width = len(self.items)
        columns = []
        shift = 0
        for item in reversed(self.items):
            if isinstance(item, IntVar):
                lower, size, labels = item.lb, item.ub - item.lb + 1, None
            elif isinstance(item, Literal):
                lower, size, labels = 0, 2, None
            else:
                labels = tuple(item.choices) + ((None,) if item.nullable else ())
                lower, size = 0, len(labels)
            bits = max(1, (size - 1).bit_length())
            indices = None if labels is None else {value: i for i, value in enumerate(labels)}
            columns.append(_Column(lower, size, shift, (1 << bits) - 1, labels, indices))
            shift += bits
        self.columns = tuple(reversed(columns))
        self._ascending_shifts = tuple(column.shift for column in columns)
        # Plain binary integer rows can be packed in bulk. Keep general
        # validation for unusual cells (including bools and int subclasses).
        binary = self.width > 0 and all(
            isinstance(item, IntVar) and item.lb == 0 and item.ub == 1
            for item in self.items
        )
        self.rows = tuple(dict.fromkeys(self._codes(allowed, binary)))

    def _codes(self, allowed, binary):
        normalize = self.model._table_normalize_value
        for raw in allowed:
            try:
                row = tuple(raw)
            except TypeError as exc:
                raise TypeError("Table rows must be iterable.") from exc
            if len(row) != self.width:
                raise ValueError("Table rows must match vector length.")
            if binary and all(type(value) is int and value in (0, 1) for value in row):
                yield int(bytes(row).translate(_BINARY_DIGITS), 2)
                continue
            code = 0
            for item, column, value in zip(self.items, self.columns, row):
                value = normalize(item, value)
                if value is _TABLE_IMPOSSIBLE:
                    break
                code |= column.encode(value) << column.shift
            else:
                yield code

    def digit(self, code: int, column: int) -> int:
        spec = self.columns[column]
        return (code >> spec.shift) & spec.mask

    def common_prefix(self, left: int, right: int) -> int:
        """Number of equal leading columns of two distinct codes."""
        return self.width - bisect_right(self._ascending_shifts, (left ^ right).bit_length() - 1)

    def anchor(self) -> int | None:
        return next((i for i, column in enumerate(self.columns)
                     if column.size >= len(self.rows)
                     and len({self.digit(code, i) for code in self.rows}) == len(self.rows)), None)


class _ValueAtoms:
    """Per-column exact-value cache shared by the enforcement directions."""

    def __init__(self, table: _TableRows):
        self.table = table
        self.cache: list[dict[int, Literal]] = [{} for _ in table.items]

    def get(self, column: int, digit: int) -> Literal:
        values = self.cache[column]
        atom = values.get(digit)
        if atom is None:
            value = self.table.columns[column].decode(digit)
            atom = self.table.model._table_value_atom(self.table.items[column], value)
            assert atom is not None
            values[digit] = atom
        return atom

    def dimacs(self, column: int, digit: int) -> int:
        return self.table.model._lit_to_dimacs(self.get(column, digit))


class _DirectTable:
    """Existing row-selector and support encodings, emitted into packed CNF."""

    def __init__(self, table: _TableRows, atoms: _ValueAtoms, anchor: int | None):
        self.table = table
        self.model = table.model
        self.atoms = atoms
        self.anchor = anchor
        self._prepared = False
        self._dims: list[dict[int, int]] = []

    def _prepare(self):
        if self._prepared:
            return
        self._dims = [{} for _ in self.table.items]
        # Preserve the old row-major value-predicate allocation order.
        for code in self.table.rows:
            for i, spec in enumerate(self.table.columns):
                digit = (code >> spec.shift) & spec.mask
                if digit not in self._dims[i]:
                    self._dims[i][digit] = self.atoms.dimacs(i, digit)
        self._prepared = True

    def _row(self, code):
        return tuple(dims[(code >> spec.shift) & spec.mask]
                     for dims, spec in zip(self._dims, self.table.columns))

    def _binary_rows(self):
        # Bidirectional supports; key by values, not potentially shared IDs.
        left: dict[int, tuple[int, list[int]]] = {}
        right: dict[int, tuple[int, list[int]]] = {}
        for code in self.table.rows:
            a, b = self._row(code)
            left.setdefault(self.table.digit(code, 0), (a, []))[1].append(b)
            right.setdefault(self.table.digit(code, 1), (b, []))[1].append(a)
        yield tuple(a for a, _ in left.values())
        yield tuple(b for b, _ in right.values())
        for a, bs in left.values():
            if len(bs) < len(right):
                yield (-a, *bs)
        for b, aa in right.values():
            if len(aa) < len(left):
                yield (-b, *aa)

    def positive(self) -> ClauseGroup:
        rows, width = self.table.rows, self.table.width
        if not rows:
            return ClauseGroup._from_dimacs_trusted(self.model, [()])
        if width == 0:
            return ClauseGroup._from_dimacs_trusted(self.model, ())
        self._prepare()
        if width == 1:
            return ClauseGroup._from_dimacs_trusted(self.model, [tuple(self._row(c)[0] for c in rows)])
        if width == 2:
            return ClauseGroup._from_dimacs_trusted(self.model, self._binary_rows())
        if len(rows) == 1:
            return ClauseGroup._from_dimacs_trusted(self.model, ((a,) for a in self._row(rows[0])))
        selectors = ([self.model.bool().id for _ in rows] if self.anchor is None
                     else [self._dims[self.anchor][self.table.digit(c, self.anchor)] for c in rows])
        cnf = ClauseStorage()
        cnf.append(selectors)
        for selector, code in zip(selectors, rows):
            cnf.extend((-selector, atom) for i, atom in enumerate(self._row(code))
                       if i != self.anchor)
        return ClauseGroup._from_dimacs_trusted(self.model, cnf)

    def negative(self) -> ClauseGroup:
        self._prepare()
        return ClauseGroup._from_dimacs_trusted(
            self.model, (tuple(-a for a in self._row(code)) for code in self.table.rows)
        )


def _independent_columns(table: _TableRows) -> bool:
    """Reject known shared encodings, without inspecting the surrounding CNF."""
    owners = set()
    literals = set()
    for item in table.items:
        if isinstance(item, Literal):
            if item.id in literals or isinstance(item, _PredicateLiteral):
                return False
            # A defined literal can alias a value predicate or another
            # column indirectly, including a nullable enum's None indicator.
            if item.id in table.model._pending_literal_defs:
                return False
            literals.add(item.id)
        else:
            if id(item) in owners or isinstance(item, IntVar) and item._is_view:
                return False
            owners.add(id(item))
    if literals:
        for item in table.items:
            if isinstance(item, IntVar):
                ids = item._binary_view if item._binary_primary else item._threshold_ids()
                assert ids is not None
                if any(lit in ids for lit in literals):
                    return False
                if any(lit.id in literals for lit in item._eq_lits.values()):
                    return False
                if any(lit.id in literals for lit in item._cmp_cache.values()):
                    return False
            elif isinstance(item, EnumVar):
                if any(lit.id in literals for lit in item._choice_lits.values()):
                    return False
    return True


def _full_domain(table: _TableRows) -> tuple[bool, int | None]:
    """Recognize the full Cartesian product or exactly one missing row."""
    size = 1
    for column in table.columns:
        size *= column.size
        if size > len(table.rows) + 1:
            return False, None
    if len(table.rows) == size:
        return True, None
    if len(table.rows) + 1 != size:
        return False, None
    # In the complete product, each digit occurs size / domain_size times.
    # Recover the sole missing code without enumerating the product.
    total = sum(((size // c.size) * (c.size * (c.size - 1) // 2)) << c.shift
                for c in table.columns)
    return True, total - sum(table.rows)


class _PatternTable:
    """A disjunction of partial rows; absent columns allow their full domain."""

    def __init__(self, table: _TableRows, atoms: _ValueAtoms, paths):
        self.model = table.model
        self.atoms = atoms
        self.paths = paths

    def _rows(self):
        return (tuple(self.atoms.dimacs(i, digit) for i, digit in path) for path in self.paths)

    def positive(self):
        rows = list(self._rows())
        if len(rows) == 1:
            return ClauseGroup._from_dimacs_trusted(self.model, ((a,) for a in rows[0]))
        selectors = [self.model.bool().id for _ in rows]
        clauses = ClauseStorage([selectors])
        for s, row in zip(selectors, rows):
            clauses.extend((-s, a) for a in row)
        return ClauseGroup._from_dimacs_trusted(self.model, clauses)

    def negative(self):
        return ClauseGroup._from_dimacs_trusted(
            self.model, (tuple(-a for a in row) for row in self._rows())
        )


class _CircuitTable:
    """One exact membership signal, shared by positive and negative use."""

    def __init__(self, table: _TableRows, atoms: _ValueAtoms, diagram: _Diagram):
        self.model = table.model
        self.atoms = atoms
        self.diagram = diagram
        self._signal = None

    def _membership(self):
        if self._signal is None:
            signals = [False, True]
            with ExactCircuit(self.model, shared=True) as circuit:
                for node in self.diagram.nodes[2:]:
                    assert node is not None
                    by_child: dict[int, list[Literal]] = {}
                    for digit, child in node.arcs:
                        by_child.setdefault(child, []).append(self.atoms.get(node.column, digit))
                    signals.append(circuit.or_many(
                        circuit.and2(signals[child], circuit.or_many(labels))
                        for child, labels in by_child.items()
                    ))
            self._signal = signals[self.diagram.root]
        return self._signal

    def positive(self):
        return self.model._as_clausegroup(self._membership())

    def negative(self):
        value = self._membership()
        return self.model._as_clausegroup(not value if isinstance(value, bool) else ~value)


def _likely_full_domain_paths(table: _TableRows, ordered: list[int]) -> bool:
    """Cheap negative-only filter; a false negative merely retains direct CNF."""
    columns = [i for i, c in enumerate(table.columns) if 2 <= c.size <= 4]
    if len(columns) > 16:
        columns = [columns[i * len(columns) // 16] for i in range(16)]
    if not columns:
        return False
    rows = len(ordered)
    samples = min(32, rows)
    hits = 0
    for j in range(samples):
        code = ordered[j * rows // samples]
        for i in columns:
            c = table.columns[i]
            digit = table.digit(code, i)
            base = code - (digit << c.shift)
            for value in range(c.size):
                if value == digit:
                    continue
                other = base + (value << c.shift)
                index = bisect_left(ordered, other)
                if index == rows or ordered[index] != other:
                    break
            else:
                hits += 1
                break
        if hits >= max(2, samples // 4):
            return True
    return False


class _AdaptiveTable:
    """Lazily select one bounded diagram, without speculative SAT allocation."""

    def __init__(self, table: _TableRows, atoms: _ValueAtoms, direct: _DirectTable):
        self.table = table
        self.atoms = atoms
        self.direct = direct
        self._attempted = False
        self._diagram: _Diagram | None = None
        self._positive_backend: _DirectTable | _PatternTable | _CircuitTable | None = None

    def _plan(self, ordered: list[int] | None = None) -> _Diagram | None:
        if not self._attempted:
            self._attempted = True
            self._diagram = build_diagram(self.table, sorted(self.table.rows) if ordered is None else ordered)
        return self._diagram

    def _patterns(self, diagram: _Diagram) -> _PatternTable | None:
        paths = diagram.compact_paths(len(self.table.rows), self.table.width)
        return None if paths is None else _PatternTable(self.table, self.atoms, paths)

    def positive(self):
        if self._positive_backend is None:
            diagram = self._plan()
            if diagram is None:
                self._positive_backend = self.direct
            else:
                patterns = self._patterns(diagram) if diagram.prefer_paths() else None
                self._positive_backend = (patterns if patterns is not None
                                          else _CircuitTable(self.table, self.atoms, diagram))
        return self._positive_backend.positive()

    def negative(self):
        # Reification reuses the already selected representation. Standalone
        # negative enforcement retains its zero-selector guarantee.
        if self._positive_backend is not None:
            return self._positive_backend.negative()
        if not self._attempted and (_MIN_NEGATIVE_CELLS <= len(self.table.rows) * self.table.width
                                    and len(self.table.rows) <= _MAX_NEGATIVE_ROWS):
            ordered = sorted(self.table.rows)
            if _likely_full_domain_paths(self.table, ordered):
                self._plan(ordered)
        if self._diagram is not None:
            patterns = self._patterns(self._diagram)
            if patterns is not None:
                return patterns.negative()
        return self.direct.negative()


def table_constraint(model: Model, items: Sequence, allowed: Iterable[Sequence]) -> ClauseGroup:
    items = tuple(items)
    for item in items:
        if not isinstance(item, (Literal, IntVar, EnumVar)):
            raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")
        if item._model is not model:
            raise ValueError("Table items must belong to this model.")
    table = _TableRows(model, items, allowed)
    if table.width == 1 and isinstance(items[0], IntVar):
        return items[0]._allowed_values(table.columns[0].decode(c) for c in table.rows)

    atoms = _ValueAtoms(table)
    anchor = table.anchor() if table.width >= 3 and len(table.rows) > 1 else None
    direct = _DirectTable(table, atoms, anchor)
    backend: _DirectTable | _AdaptiveTable = direct
    if (anchor is None and table.width >= 3 and len(table.rows) > 1
            and len(table.rows) * table.width >= _MIN_CELLS
            and _independent_columns(table)):
        full, hole = _full_domain(table)
        if full:
            if hole is None:
                return _ReifiableClauseGroup(model, lambda: ClauseGroup._from_dimacs_trusted(model, ()),
                                             lambda: ClauseGroup._from_dimacs_trusted(model, [()]))
            # Swap the enforcement directions of the one missing row.
            missing = _PatternTable(table, atoms, [tuple(
                (i, table.digit(hole, i)) for i in range(table.width)
            )])
            return _ReifiableClauseGroup(model, missing.negative, missing.positive)
        backend = _AdaptiveTable(table, atoms, direct)
    return _ReifiableClauseGroup(model, backend.positive, backend.negative)

"""Compact finite-domain tables and private, cost-based encoder selection."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from numbers import Integral
from itertools import product
from typing import TYPE_CHECKING, Iterable, Sequence

from hermax.internal._clause_storage import ClauseStorage
from ..compilation.circuit import ExactCircuit
from .table_mdd import _Diagram, build_diagram
from .common import _or_indicator
from ..expressions import Clause, ClauseGroup, Literal, _PredicateLiteral, _ReifiableClauseGroup
from ..variables import EnumVar, IntVar
from ..compilation.presolve.native_metadata import SemanticGlobal, GlobalFacts

if TYPE_CHECKING:
    from ..core import Model

_TABLE_IMPOSSIBLE = object()
STAR = object()
_MIN_CELLS = 512
_MIN_NEGATIVE_CELLS = 2048
_MAX_NEGATIVE_ROWS = 100_000
_BINARY_DIGITS = bytes.maketrans(b"\x00\x01", b"01")


def remove_subsumed_rows(rows, wildcard):
    """Remove redundant rows when the number of masks is small."""
    if rows:
        universal = (wildcard,) * len(rows[0])
        if universal in rows:
            return [universal]
    masks = {}
    for row in rows:
        positions = tuple(i for i, value in enumerate(row) if value is not wildcard)
        masks.setdefault(positions, []).append(row)
        if len(masks) > 16:
            return rows
    kept = set()
    projections = []
    for positions in sorted(masks, key=len):
        position_set = set(positions)
        candidates = [
            (mask, values) for mask, columns, values in projections if columns <= position_set
        ]
        current = set()
        for row in masks[positions]:
            if any(tuple(row[i] for i in mask) in values for mask, values in candidates):
                continue
            kept.add(row)
            current.add(tuple(row[i] for i in positions))
        if current:
            projections.append((positions, position_set, current))
    return [row for row in rows if row in kept]


def _normalize_value(item, value) -> object:
    """Validate and normalize a table cell without allocating literals."""
    if isinstance(item, Literal):
        if isinstance(value, bool):
            return bool(value)
        if isinstance(value, Integral) and int(value) in (0, 1):
            return bool(int(value))
        raise TypeError("Boolean table columns must contain bools or 0/1 integers.")
    if isinstance(item, IntVar):
        if isinstance(value, bool) or not isinstance(value, Integral):
            raise TypeError("Integer table columns must contain integers.")
        normalized = int(value)
        if normalized < item.lb or normalized > item.ub:
            return _TABLE_IMPOSSIBLE
        return normalized
    if isinstance(item, EnumVar):
        if value is None:
            if not item.nullable:
                raise ValueError("Table row uses None for a non-nullable enum.")
            return None
        item._choice_literal(value)
        return value
    raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")


def _value_atom(item, value) -> Literal:
    """Return the exact literal for a validated and normalized cell."""
    if isinstance(item, Literal):
        return item if value else ~item
    if isinstance(item, IntVar):
        if type(item) is IntVar:
            # Atoms are requested only by native table lowering. Use the
            # committed physical domain rather than allocating semantic
            # equality proxies for all cells of an unencoded primary.
            owner = item._lowering_integer()
            if not owner.lb <= value <= owner.ub:
                return item._model._get_bool_constant_literal(False)
            # Preserve identity when a public predicate was already exposed.
            if item._lazy_predicates is not None:
                cached = item._lazy_predicates.get(("eq", value))
                if cached is not None:
                    return cached
            return owner == value
        return item == value
    return item._none_indicator() if value is None else item._choice_lits[value]


@dataclass(frozen=True)
class _Column:
    lower: int
    size: int
    shift: int
    mask: int
    labels: tuple | None

    def decode(self, digit: int):
        return digit + self.lower if self.labels is None else self.labels[digit]


class _TableRows:
    """Snapshot and deduplicate packed integers in encounter order.

    Codes store offsets within domains; packing does not realize predicates.
    """

    def __init__(
        self, model: Model, items: Sequence, allowed: Iterable[Sequence], *, wildcards=False
    ):
        self.model = model
        self.items = tuple(items)
        self.width = len(self.items)
        columns = []
        index_maps = []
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
            columns.append(_Column(lower, size, shift, (1 << bits) - 1, labels))
            index_maps.append(indices)
            shift += bits
        self.columns = tuple(reversed(columns))
        self._ascending_shifts = tuple(column.shift for column in columns)
        # Plain binary integer rows can be packed in bulk. Keep general
        # validation for unusual cells (including bools and int subclasses).
        binary = self.width > 0 and all(
            isinstance(item, IntVar) and item.lb == 0 and item.ub == 1 for item in self.items
        )
        self.patterns = {}
        self.rows = tuple(
            dict.fromkeys(self._codes(allowed, binary, wildcards, tuple(reversed(index_maps))))
        )

    def _codes(self, allowed, binary, wildcards, index_maps):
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
            partial = False
            for item, column, indices, value in zip(self.items, self.columns, index_maps, row):
                if wildcards and value is STAR:
                    partial = True
                    continue
                # Ordinary integer cells dominate small CP tables. Avoid
                # ABC checks and duplicate conversion for exact Python ints.
                if type(item) is IntVar and type(value) is int:
                    if not item.lb <= value <= item.ub:
                        break
                    digit = value - column.lower
                else:
                    value = _normalize_value(item, value)
                    if value is _TABLE_IMPOSSIBLE:
                        break
                    digit = int(value) - column.lower if indices is None else indices[value]
                code |= digit << column.shift
            else:
                if partial:
                    pattern = tuple(
                        STAR if value is STAR else self.digit(code, i)
                        for i, value in enumerate(row)
                    )
                    self.patterns[pattern] = None
                else:
                    yield code

    def digit(self, code: int, column: int) -> int:
        spec = self.columns[column]
        return (code >> spec.shift) & spec.mask

    def common_prefix(self, left: int, right: int) -> int:
        """Number of equal leading columns of two distinct codes."""
        return self.width - bisect_right(self._ascending_shifts, (left ^ right).bit_length() - 1)

    def anchor(self) -> int | None:
        return next(
            (
                i
                for i, column in enumerate(self.columns)
                if column.size >= len(self.rows)
                and len({self.digit(code, i) for code in self.rows}) == len(self.rows)
            ),
            None,
        )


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
            atom = _value_atom(self.table.items[column], value)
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
        # None means unprepared; even an empty prepared table is a result.
        self._dims: list[dict[int, int]] | None = None

    def _prepare(self):
        if self._dims is not None:
            return
        dims = [{} for _ in self.table.items]
        # Preserve the old row-major value-predicate allocation order.
        for code in self.table.rows:
            for i, spec in enumerate(self.table.columns):
                digit = (code >> spec.shift) & spec.mask
                if digit not in dims[i]:
                    dims[i][digit] = self.atoms.dimacs(i, digit)
        self._dims = dims

    def _row(self, code):
        return tuple(
            dims[(code >> spec.shift) & spec.mask]
            for dims, spec in zip(self._dims, self.table.columns)
        )

    def _binary_rows(self):
        # Bidirectional supports; key by values, not potentially shared IDs.
        left: dict[int, tuple[int, list[int]]] = {}
        right: dict[int, tuple[int, list[int]]] = {}
        left_spec, right_spec = self.table.columns
        left_dims, right_dims = self._dims
        for code in self.table.rows:
            i = (code >> left_spec.shift) & left_spec.mask
            j = (code >> right_spec.shift) & right_spec.mask
            a, b = left_dims[i], right_dims[j]
            left.setdefault(i, (a, []))[1].append(b)
            right.setdefault(j, (b, []))[1].append(a)
        yield tuple(a for a, _ in left.values())
        yield tuple(b for b, _ in right.values())
        for a, bs in left.values():
            if len(bs) < len(right):
                yield (-a, *bs)
        for b, aa in right.values():
            if len(aa) < len(left):
                yield (-b, *aa)

    def _listed(self, column, item, digits, supports):
        """Exclude the values of a column that occur in no row."""
        if isinstance(item, Literal):
            return [(dim,) for dim in self._dims[column].values()]
        labels = [self.table.columns[column].decode(digit) for digit in digits]
        if isinstance(item, EnumVar):
            rejected = [
                (-item._model._lit_to_dimacs(item == c),) for c in item.choices if c not in labels
            ]
            if item.nullable and None not in labels:
                rejected.append(item.is_in(item.choices).dimacs)
            return rejected
        if item.encoding == "binary" and not supports:
            # Interior gaps would need new comparators over the bits.
            return ()
        return item.is_in(labels)._enforcement_rows()

    def positive(self, *, supports=False) -> ClauseGroup:
        rows, width = self.table.rows, self.table.width
        if not rows:
            return ClauseGroup._from_dimacs_trusted(self.model, [()])
        if width == 0:
            return ClauseGroup._from_dimacs_trusted(self.model, ())
        self._prepare()
        if width == 1:
            return ClauseGroup._from_dimacs_trusted(
                self.model, [tuple(self._row(c)[0] for c in rows)]
            )
        if width == 2:
            return ClauseGroup._from_dimacs_trusted(self.model, self._binary_rows())
        if len(rows) == 1:
            return ClauseGroup._from_dimacs_trusted(self.model, ((a,) for a in self._row(rows[0])))
        selectors = (
            [self.model.bool().id for _ in rows]
            if self.anchor is None
            else [self._dims[self.anchor][self.table.digit(c, self.anchor)] for c in rows]
        )
        cnf = ClauseStorage([selectors])
        # Emit a single stream, without one temporary row tuple and native
        # extend call for every selector. The prepared atoms retain the
        # original row-major allocation and clause order.
        columns = tuple(
            (dims, spec.shift, spec.mask)
            for i, (dims, spec) in enumerate(zip(self._dims, self.table.columns))
            if i != self.anchor
        )
        cnf.extend(
            (-selector, dims[(code >> shift) & mask])
            for selector, code in zip(selectors, rows)
            for dims, shift, mask in columns
        )
        # Every value needs a live row: unit propagation is arc consistent.
        for i, (item, spec) in enumerate(zip(self.table.items, self.table.columns)):
            by_digit = {}
            for selector, code in zip(selectors, rows):
                by_digit.setdefault(self.table.digit(code, i), []).append(selector)
            if len(by_digit) < spec.size:
                cnf.extend(self._listed(i, item, by_digit, supports))
            if i != self.anchor:
                cnf.extend((-self._dims[i][d], *matches) for d, matches in by_digit.items())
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
            if id(item) in owners or (
                isinstance(item, IntVar)
                and (getattr(item, "_ready", True) is False or item._is_view)
            ):
                return False
            owners.add(id(item))
    if literals:
        for item in table.items:
            if isinstance(item, IntVar):
                if type(item) is IntVar and (
                    item._encoding_pending or item._compact_owner is not None
                ):
                    # Independence is an optimization, not a reason to allocate.
                    return False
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
    total = sum(((size // c.size) * (c.size * (c.size - 1) // 2)) << c.shift for c in table.columns)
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
                    signals.append(
                        circuit.or_many(
                            circuit.and2(signals[child], circuit.or_many(labels))
                            for child, labels in by_child.items()
                        )
                    )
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
            self._diagram = build_diagram(
                self.table, sorted(self.table.rows) if ordered is None else ordered
            )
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
                self._positive_backend = (
                    patterns
                    if patterns is not None
                    else _CircuitTable(self.table, self.atoms, diagram)
                )
        return self._positive_backend.positive()

    def negative(self):
        # Reification reuses the already selected representation. Standalone
        # negative enforcement retains its zero-selector guarantee.
        if self._positive_backend is not None:
            return self._positive_backend.negative()
        if not self._attempted and (
            _MIN_NEGATIVE_CELLS <= len(self.table.rows) * self.table.width
            and len(self.table.rows) <= _MAX_NEGATIVE_ROWS
        ):
            ordered = sorted(self.table.rows)
            if _likely_full_domain_paths(self.table, ordered):
                self._plan(ordered)
        if self._diagram is not None:
            patterns = self._patterns(self._diagram)
            if patterns is not None:
                return patterns.negative()
        return self.direct.negative()


def _exact_rows(model, atoms, paths, flag):
    matches = [~_or_indicator(model, (~atoms.get(i, digit) for i, digit in path)) for path in paths]
    return Clause(model, matches).iff(flag)


def table(model, items, allowed, *, wildcards=False, supports=False) -> ClauseGroup:
    items = [
        model._get_bool_constant_literal(item)
        if isinstance(item, bool)
        else model.as_int(int(item))
        if isinstance(item, Integral)
        else item
        for item in items
    ]
    for item in items:
        if not isinstance(item, (Literal, IntVar, EnumVar)):
            raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")
        if item._model is not model:
            raise ValueError("Table items must belong to this model.")

    table = _TableRows(model, items, allowed, wildcards=wildcards)
    atoms = _ValueAtoms(table)

    # Mixed columns and views can also require physical integer lowering.
    # Do not lose the native deferred marker just because other columns
    # are Boolean/enum or the integer owners have already been compiled.
    group_type = (
        SemanticGlobal
        if any(isinstance(item, IntVar) for item in items)
        or model._definitions.requires_compilation(
            item.id for item in items if isinstance(item, Literal)
        )
        else _ReifiableClauseGroup
    )
    if (
        group_type is SemanticGlobal
        and 1 <= table.width <= 16
        and len(table.rows) <= 256
        and all(type(x) is IntVar and not x._is_view for x in items)
    ):
        rows = [
            tuple(col.decode(table.digit(code, i)) for i, col in enumerate(table.columns))
            for code in table.rows
        ]
        complete = True
        for pattern in table.patterns:
            choices = []
            size = 1
            for col, digit in zip(table.columns, pattern):
                size *= col.size if digit is STAR else 1
                if size + len(rows) > 256:
                    complete = False
                    break
                choices.append(
                    range(col.lower, col.lower + col.size)
                    if digit is STAR
                    else (col.decode(digit),)
                )
            if not complete:
                break
            rows.extend(product(*choices))
        if complete:
            facts = GlobalFacts(relations=((tuple(items), tuple(dict.fromkeys(rows))),), exact=True)

            def group_type(model, positive, negative, **kwargs):
                return SemanticGlobal(model, positive, negative, facts=facts, **kwargs)

    if table.patterns:
        # Share partial paths with the decision diagram, without expanding STAR.
        rows = list(table.patterns)
        rows.extend(tuple(table.digit(code, i) for i in range(table.width)) for code in table.rows)
        paths = [
            tuple((i, d) for i, d in enumerate(row) if d is not STAR)
            for row in remove_subsumed_rows(rows, STAR)
        ]
        patterns = _PatternTable(table, atoms, paths)
        return group_type(
            model,
            patterns.positive,
            patterns.negative,
            iff_builder=lambda flag: _exact_rows(model, atoms, paths, flag),
        )

    if table.width == 1 and isinstance(items[0], IntVar):
        return items[0]._allowed_values(table.columns[0].decode(c) for c in table.rows)

    anchor = table.anchor() if table.width >= 3 and len(table.rows) > 1 else None
    direct = _DirectTable(table, atoms, anchor)
    if supports:

        def lookup_iff(flag):
            paths = (
                tuple((i, table.digit(code, i)) for i in range(table.width)) for code in table.rows
            )
            return _exact_rows(model, atoms, paths, flag)

        return group_type(
            model, lambda: direct.positive(supports=True), direct.negative, iff_builder=lookup_iff
        )

    backend: _DirectTable | _AdaptiveTable = direct
    if (
        anchor is None
        and table.width >= 3
        and len(table.rows) > 1
        and len(table.rows) * table.width >= _MIN_CELLS
        and _independent_columns(table)
    ):
        full, hole = _full_domain(table)
        if full:
            if hole is None:
                return group_type(
                    model,
                    lambda: ClauseGroup._from_dimacs_trusted(model, ()),
                    lambda: ClauseGroup._from_dimacs_trusted(model, [()]),
                )
            # Swap the enforcement directions of the one missing row.
            missing = _PatternTable(
                table, atoms, [tuple((i, table.digit(hole, i)) for i in range(table.width))]
            )
            return group_type(model, missing.negative, missing.positive)
        backend = _AdaptiveTable(table, atoms, direct)
    return group_type(model, backend.positive, backend.negative)

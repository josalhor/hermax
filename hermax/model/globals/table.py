"""Extensional constraints and sparse wildcard-row preprocessing."""

from numbers import Integral
from typing import cast

from ..expressions import Clause, ClauseGroup, Literal, _ReifiableClauseGroup
from ..variables import EnumVar, IntVar
from .common import _or_indicator

_TABLE_IMPOSSIBLE = object()
STAR = object()


def remove_subsumed_rows(rows, wildcard):
    """Remove redundant rows when the number of masks is small."""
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
        return item == value
    return item._none_indicator() if value is None else item._choice_lits[value]


def table(model, items, allowed, *, wildcards=False, supports=False) -> ClauseGroup:
    items_list = [
        model._get_bool_constant_literal(item) if isinstance(item, bool)
        else model.as_int(int(item)) if isinstance(item, Integral) else item
        for item in items
    ]
    for item in items_list:
        if not isinstance(item, (Literal, IntVar, EnumVar)):
            raise TypeError("Model.table() items must be Literal, IntVar, or EnumVar instances.")
        if item._model is not model:
            raise ValueError("Table items must belong to this model.")

    norm_rows: list[tuple[object, ...]] = []
    seen: set[tuple[object, ...]] = set()
    width = len(items_list)
    for raw_row in allowed:
        try:
            row = tuple(raw_row)
        except TypeError as exc:
            raise TypeError("Table rows must be iterable.") from exc
        if len(row) != width:
            raise ValueError("Table rows must match vector length.")
        normalized: list[object] = []
        impossible = False
        for item, value in zip(items_list, row):
            normalized_value = STAR if wildcards and value is STAR else _normalize_value(item, value)
            if normalized_value is _TABLE_IMPOSSIBLE:
                impossible = True
                break
            normalized.append(normalized_value)
        if impossible:
            continue
        norm_row = tuple(normalized)
        if norm_row in seen:
            continue
        seen.add(norm_row)
        norm_rows.append(norm_row)

    has_wildcards = wildcards and any(any(value is STAR for value in row) for row in norm_rows)
    if has_wildcards:
        if any(all(value is STAR for value in row) for row in norm_rows):
            norm_rows = [(STAR,) * width]
        else:
            norm_rows = remove_subsumed_rows(norm_rows, STAR)
    elif width == 1 and isinstance(items_list[0], IntVar):
        return items_list[0]._allowed_values(cast(int, row[0]) for row in norm_rows)

    row_atoms = None

    def _get_row_atoms():
        nonlocal row_atoms
        if row_atoms is None:
            row_atoms = [
                tuple(_value_atom(item, value)
                      for item, value in zip(items_list, row) if value is not STAR)
                for row in norm_rows
            ]
        return row_atoms

    def _build() -> ClauseGroup:
        if not norm_rows:
            return ClauseGroup(model, [Clause(model, [])])
        if width == 0:
            return ClauseGroup(model, [])
        row_atoms = _get_row_atoms()
        if has_wildcards:
            if len(row_atoms) == 1:
                return ClauseGroup(model, [Clause(model, [atom]) for atom in row_atoms[0]])
            selectors = [model.fresh_internal_bool() for _ in row_atoms]
            clauses = [Clause(model, selectors)]
            clauses.extend(Clause(model, [~selector, atom])
                           for selector, atoms in zip(selectors, row_atoms) for atom in atoms)
            return ClauseGroup(model, clauses)
        if width == 1:
            return ClauseGroup(model, [Clause(model, [atoms[0] for atoms in row_atoms])])
        if width == 2:
            clauses: list[Clause] = []
            by_left: dict[object, tuple[Literal, list[Literal]]] = {}
            by_right: dict[object, tuple[Literal, list[Literal]]] = {}
            for normalized, atoms in zip(norm_rows, row_atoms):
                left_value, right_value = normalized
                left_atom, right_atom = atoms
                left_entry = by_left.setdefault(left_value, (left_atom, []))
                left_entry[1].append(right_atom)
                right_entry = by_right.setdefault(right_value, (right_atom, []))
                right_entry[1].append(left_atom)
            clauses.append(Clause(model, [entry[0] for entry in by_left.values()]))
            clauses.append(Clause(model, [entry[0] for entry in by_right.values()]))
            for left_atom, right_atoms in by_left.values():
                if len(right_atoms) < len(by_right):
                    clauses.append(Clause(model, [~left_atom, *right_atoms]))
            for right_atom, left_atoms in by_right.values():
                if len(left_atoms) < len(by_left):
                    clauses.append(Clause(model, [~right_atom, *left_atoms]))
            return ClauseGroup(model, clauses)
        if len(row_atoms) == 1:
            return ClauseGroup(model, [Clause(model, [atom]) for atom in row_atoms[0]])

        anchor = next((i for i in range(width)
                       if len({row[i] for row in norm_rows}) == len(norm_rows)), None)
        selectors = ([atoms[anchor] for atoms in row_atoms] if anchor is not None
                     else [model.bool() for _ in row_atoms])
        clauses = [Clause(model, selectors)]
        for selector, atoms in zip(selectors, row_atoms):
            clauses.extend(Clause(model, [~selector, atom])
                           for i, atom in enumerate(atoms) if i != anchor)
        if supports:
            # A lookup also propagates backwards from values to coordinates.
            for i, item in enumerate(items_list):
                by_value = {}
                for selector, row in zip(selectors, norm_rows):
                    by_value.setdefault(row[i], []).append(selector)
                clauses.extend(item.is_in(by_value).materialize_semantic())
                if i != anchor:
                    clauses.extend(Clause(model, [~(item == v), *matches])
                                   for v, matches in by_value.items())
        return ClauseGroup(model, clauses)

    def _build_negative() -> ClauseGroup:
        return ClauseGroup(model, [
            Clause(model, [~atom for atom in atoms]) for atoms in _get_row_atoms()
        ])

    def _build_iff(flag):
        # One exact match per row. A failed row now propagates even
        # when the caller has not yet assigned the output.
        matches = [~_or_indicator(model, (~atom for atom in atoms))
                   for atoms in _get_row_atoms()]
        return Clause(model, matches).iff(flag)

    return _ReifiableClauseGroup(
        model, _build, _build_negative, iff_builder=_build_iff if has_wildcards or supports else None
    )

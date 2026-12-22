"""Bounded reduction of sorted finite-domain rows into a decision diagram.

Only packed values are considered here; no speculative SAT allocation.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .table import _TableRows

_MAX_NODES = 100_000
_MAX_ARCS = 250_000
_MAX_PATH_CELLS = 100_000


@dataclass(frozen=True)
class _Node:
    column: int
    arcs: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class _Diagram:
    # Index 1 is the accepting terminal. Absent arcs reject.
    nodes: tuple[_Node | None, ...]
    root: int
    clauses: int
    variables: int
    path_count: int
    path_cells: int

    def compact_paths(self, rows: int, width: int):
        """Return a bounded cover of singleton/full-domain patterns."""
        if (
            self.path_count > rows // 2
            or self.path_cells > rows * width // 2
            or self.path_count + self.path_cells > _MAX_PATH_CELLS
        ):
            return None
        paths = []
        if self.root == 1:
            return [()]
        # One mutable prefix for the DFS. Copy only completed paths rather
        # than every partial prefix (quadratic on a long singleton chain).
        path = []
        root = self.nodes[self.root]
        assert root is not None
        stack = [(root.column, iter(root.arcs))]
        while stack:
            column, arcs = stack[-1]
            arc = next(arcs, None)
            if arc is None:
                stack.pop()
                if path:
                    path.pop()
                continue
            digit, child = arc
            path.append((column, digit))
            if child == 1:
                paths.append(tuple(path))
                path.pop()
            else:
                node = self.nodes[child]
                assert node is not None
                stack.append((node.column, iter(node.arcs)))
        return paths

    def prefer_paths(self) -> bool:
        # Only replace the circuit with row selectors for a substantial
        # further saving. One pattern is an ordinary conjunction of literals.
        return self.path_count == 1 or (
            self.path_cells + 1 + self.path_count <= self.clauses // 2
            and self.path_count <= self.variables // 2
        )


class _BudgetExceeded(Exception):
    pass


class _DiagramBuilder:
    def __init__(self, table: _TableRows):
        self.table = table
        rows, width = len(table.rows), table.width
        # Upper bounds for an exact circuit versus positive row selectors,
        # excluding shared value predicates; reserve two enforcement clauses.
        self.clause_limit = (rows * width + 1) // 2 - 2
        self.literal_limit = rows * (2 * width + 1) // 2 - 2
        self.variable_limit = rows // 2
        self.clauses = self.literals = self.variables = self.arcs = 0
        self.active_arcs = 0
        self.nodes: list[_Node | None] = [None, None]
        self.unique: list[dict[tuple[tuple[int, int], ...], int]] = [{} for _ in range(width)]
        self.frontier: list[dict[int, int]] = [{} for _ in range(width)]
        self.path_counts = [0, 1]
        self.path_cells = [0, 0]

    def _charge_or(self, size: int) -> None:
        if size > 1:
            self.clauses += size + 1
            self.literals += 3 * size + 1
            self.variables += 1

    def _add_arc(self, column: int, digit: int, child: int) -> None:
        frontier = self.frontier[column]
        if digit not in frontier:
            self.active_arcs += 1
            if self.active_arcs > _MAX_ARCS:
                raise _BudgetExceeded
        frontier[digit] = child

    def _clear(self, column: int) -> None:
        self.active_arcs -= len(self.frontier[column])
        self.frontier[column].clear()

    def _intern(self, column: int) -> int:
        arcs = tuple(sorted(self.frontier[column].items()))
        # Eliminate a layer only if every legal value leads to the same child.
        if len(arcs) == self.table.columns[column].size and all(
            child == arcs[0][1] for _, child in arcs
        ):
            return arcs[0][1]
        existing = self.unique[column].get(arcs)
        if existing is not None:
            return existing
        by_child = Counter(child for _, child in arcs)
        for child, size in by_child.items():
            self._charge_or(size)
            if child != 1:
                self.clauses += 3
                self.literals += 7
                self.variables += 1
        self._charge_or(len(by_child))
        self.arcs += len(arcs)
        if (
            len(self.nodes) - 2 >= _MAX_NODES
            or self.arcs > _MAX_ARCS
            or self.clauses > self.clause_limit
            or self.literals > self.literal_limit
            or self.variables > self.variable_limit
        ):
            raise _BudgetExceeded
        index = len(self.nodes)
        self.nodes.append(_Node(column, arcs))
        self.unique[column][arcs] = index
        # Count paths without expanding them. Counts only increase towards
        # the root, so saturation cannot hide a valid win.
        self.path_counts.append(min(_MAX_PATH_CELLS + 1, sum(self.path_counts[c] for _, c in arcs)))
        self.path_cells.append(
            min(
                _MAX_PATH_CELLS + 1,
                sum(self.path_cells[c] + self.path_counts[c] for _, c in arcs),
            )
        )
        return index

    def build(self, ordered: list[int]) -> _Diagram:
        # Finalize the previous row's suffix when a sorted row diverges.
        # Only one active trie path is needed; identical suffixes are interned.
        width = self.table.width
        previous = None
        for code in ordered:
            if previous is not None:
                prefix = self.table.common_prefix(previous, code)
                for column in range(width - 1, prefix, -1):
                    child = self._intern(column)
                    digit = self.table.digit(previous, column - 1)
                    self._add_arc(column - 1, digit, child)
                    self._clear(column)
            self._add_arc(width - 1, self.table.digit(code, width - 1), 1)
            previous = code
        assert previous is not None
        for column in range(width - 1, 0, -1):
            child = self._intern(column)
            self._add_arc(column - 1, self.table.digit(previous, column - 1), child)
            self._clear(column)
        root = self._intern(0)
        return _Diagram(
            tuple(self.nodes),
            root,
            self.clauses,
            self.variables,
            self.path_counts[root],
            self.path_cells[root],
        )


def build_diagram(table: _TableRows, ordered: list[int]) -> _Diagram | None:
    try:
        return _DiagramBuilder(table).build(ordered)
    except _BudgetExceeded:
        return None

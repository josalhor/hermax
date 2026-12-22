"""Model-owned literal definitions and their realization lifecycle.

This registry owns clauses and identities, not encoder policy or facts.
Some registered groups constrain domains or witness choices; only callers
with an exact output contract may use them as reusable arithmetic signals.
"""

from itertools import chain
from typing import Iterable, Sequence

from hermax.internal._clause_storage import ClauseStorage

from ..expressions import (
    ClauseGroup,
    Literal,
    _ensure_model,
    _requires_semantic_barrier,
    _cached_formula,
)


class LiteralDefinitions:
    __slots__ = (
        "canonical",
        "pending",
        "realized",
        "posted",
        "active",
        "explicit",
        "has_semantic_definitions",
        "_new_ids",
    )

    def __init__(self) -> None:
        self.canonical: dict[object, Literal] = {}
        self.pending: dict[int, ClauseGroup] = {}
        self.realized: set[int] = set()
        self._new_ids: list[int] = []
        self.posted: set[int] = set()
        self.active: set[int] = set()
        self.explicit: dict[int, tuple[tuple[int, ...], range]] = {}
        # A monotone hint: pure Boolean models never need a dependency walk.
        self.has_semantic_definitions = False

    def lookup(self, key):
        return self.canonical.get(key)

    def intern(self, model, key, definition=None):
        cached = self.lookup(key)
        if cached is not None:
            return cached
        lit = model.fresh_internal_bool()
        if definition is not None:
            model._register_literal_definition(lit, definition(lit))
        self.canonical[key] = lit
        return lit

    def publish(self, model, signals, definition):
        """Publish a completed multi-output group, or leave no new entries."""
        _ensure_model(model, definition)
        if any(key in self.canonical or lit.id in self.pending for key, lit in signals.items()):
            raise RuntimeError("Circuit definition publication overlaps an existing signal.")
        try:
            for lit in signals.values():
                model._register_literal_definition(lit, definition)
            self.canonical.update(signals)
        except BaseException:
            for key, lit in signals.items():
                self.canonical.pop(key, None)
                self.pending.pop(lit.id, None)
            raise

    def publish_packed(self, model, group, first_id, top_id, dependencies):
        """Publish a trusted packed encoder delta with explicit dependencies.

        All new IDs have definitions in the group. Dependencies are older
        IDs referenced by the group, so realization need not scan its rows
        or construct Python Literal objects for internal signals.
        """
        _ensure_model(model, group)
        ids = range(first_id, top_id + 1)
        if not ids or first_id <= 0 or top_id > model._top_id():
            raise ValueError("Invalid packed definition ID interval.")
        if any(not 0 < dep < first_id for dep in dependencies):
            raise ValueError("Packed definition dependencies must be older IDs.")
        if any(i in self.pending for i in ids):
            raise RuntimeError("Packed definition overlaps an existing signal.")
        key = id(group)
        try:
            self.explicit[key] = (tuple(dependencies), ids)
            self.pending.update(dict.fromkeys(ids, group))
            self._new_ids.extend(ids)
        except BaseException:
            self.explicit.pop(key, None)
            for i in ids:
                self.pending.pop(i, None)
            raise

    def register(self, model, lit: Literal, group: ClauseGroup) -> None:
        """Register deferred definition clauses for ``lit``.

        Definitions are materialized only when a constraint containing ``lit`` is
        added to the model or exported/solved.
        """
        _ensure_model(model, lit, group)
        existing = self.pending.get(lit.id)
        if _requires_semantic_barrier(group):
            self.has_semantic_definitions = True
        if existing is None:
            self._new_ids.append(lit.id)
            self.pending[lit.id] = group
            return
        if existing is group:
            return
        # Merge repeated registrations without forcing a semantic builder.
        if _requires_semantic_barrier(existing) or _requires_semantic_barrier(group):
            self.pending[lit.id] = existing & group
            self.has_semantic_definitions = True
        else:
            self.pending[lit.id] = ClauseGroup(
                model, [*existing._enforcement_rows(), *group._enforcement_rows()]
            )

    def requires_compilation(self, literal_ids):
        """Check dependencies without realizing any definition or allocating bits."""
        pending, realized = self.pending, self.realized
        if not self.has_semantic_definitions or not pending or len(pending) == len(realized):
            return False
        seen = set()
        seen_groups = set()
        stack = list(literal_ids)
        while stack:
            lit_id = abs(stack.pop())
            if lit_id in seen or lit_id in realized:
                continue
            seen.add(lit_id)
            group = pending.get(lit_id)
            if group is None:
                continue
            key = id(group)
            if key in self.posted or key in seen_groups:
                continue
            # Many output IDs can own the very same definition (e.g. an
            # enum or a packed circuit). Its dependencies are identical for
            # every output, so inspect the group only once per traversal.
            seen_groups.add(key)
            if _requires_semantic_barrier(group):
                return True
            explicit = self.explicit.get(key)
            if explicit is not None:
                stack.extend(explicit[0])
            else:
                # Read only existing rows, never _enforcement_rows() here.
                stack.extend(d for row in _cached_formula(group)._clauses for d in row)
        return False

    def realize(self, model, lit: Literal) -> None:
        self.realize_id(model, lit.id)

    def realize_id(self, model, root_id: int) -> None:
        pending = self.pending
        realized = self.realized
        active = self.active
        posted = self.posted
        stack = []

        def dependencies(group):
            explicit = self.explicit.get(id(group))
            if explicit is not None:
                yield from explicit[0]
                return
            yield from chain.from_iterable(group._enforcement_rows())

        def visit(lit_id, group):
            if id(group) in posted:
                realized.add(lit_id)
                return False
            if _requires_semantic_barrier(group):
                model._require_compilation("integer literal definition realization")
            active.add(lit_id)
            stack.append((lit_id, group, dependencies(group)))
            return True

        try:
            root = pending.get(root_id)
            if root is not None and root_id not in realized and root_id not in active:
                visit(root_id, root)
            while stack:
                lit_id, group, literals = stack[-1]
                for dim in literals:
                    dependency = abs(dim)
                    child = pending.get(dependency)
                    # Most CNF literals have no deferred definition. Avoid
                    # a Python function call for each of those occurrences.
                    if (
                        child is not None
                        and child is not group
                        and dependency not in realized
                        and dependency not in active
                        and visit(dependency, child)
                    ):
                        break
                else:
                    if id(group) not in posted:
                        model._hard.extend(group._enforcement_rows())
                        posted.add(id(group))
                        explicit = self.explicit.get(id(group))
                        if explicit is not None:
                            realized.update(explicit[1])
                    realized.add(lit_id)
                    active.discard(lit_id)
                    stack.pop()
        finally:
            active.difference_update(lit_id for lit_id, _, _ in stack)

    def realize_all(self, model) -> None:
        # Keep the historical map for dependency lookup, but visit only IDs
        # registered since the previous successful barrier. Builders can append
        # new IDs; a failed realization leaves the current batch available.
        if len(self.realized) == len(self.pending):
            self._new_ids.clear()
            return
        while self._new_ids:
            end = len(self._new_ids)
            for i in range(end):
                lit_id = self._new_ids[i]
                if lit_id not in self.realized and lit_id in self.pending:
                    self.realize_id(model, lit_id)
                    if lit_id not in self.realized:
                        raise RuntimeError("Literal definitions failed to make progress.")
            del self._new_ids[:end]

    def realize_in(self, model, group: Iterable[Sequence[int]]) -> None:
        pending_defs = self.pending
        if len(self.realized) == len(pending_defs):
            return
        realized_defs = self.realized
        ensure_realized = self.realize_id
        rows = group._enforcement_rows() if isinstance(group, ClauseGroup) else group
        if (
            type(rows) is ClauseStorage
            and type(pending_defs) is dict
            and type(realized_defs) is set
        ):
            if rows:
                rows.realize_pending(pending_defs, realized_defs, ensure_realized, model)
            return
        pending_contains = pending_defs.__contains__
        realized_contains = realized_defs.__contains__
        for clause in rows:
            for dim in clause:
                lit_id = dim if dim > 0 else -dim
                if realized_contains(lit_id) or not pending_contains(lit_id):
                    continue
                ensure_realized(model, lit_id)

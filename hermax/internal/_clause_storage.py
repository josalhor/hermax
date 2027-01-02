"""Private storage for DIMACS clauses."""

from hermax.internal._clauses import Storage


class ClauseStorage:
    __slots__ = ("_storage",)

    def __init__(self, clauses=()):
        source = clauses._storage if isinstance(clauses, ClauseStorage) else clauses
        self._storage = Storage(source)

    @classmethod
    def _wrap(cls, storage):
        result = cls.__new__(cls)
        result._storage = storage
        return result

    def __len__(self):
        return len(self._storage)

    def __iter__(self):
        return iter(self._storage)

    def __getitem__(self, index):
        return self._storage[index]

    def __delitem__(self, index):
        del self._storage[index]

    def __eq__(self, other):
        try:
            return [tuple(row) for row in self] == [tuple(row) for row in other]
        except TypeError:
            return False

    def __add__(self, other):
        if not isinstance(other, ClauseStorage):
            other = ClauseStorage(other)
        return self._wrap(self._storage + other._storage)

    def __radd__(self, other):
        return ClauseStorage(other) + self

    def __contains__(self, clause):
        value = tuple(clause)
        return any(tuple(row) == value for row in self)

    def clear(self):
        del self._storage[:]

    def append(self, clause):
        self._storage.append(clause)

    def extend(self, clauses):
        source = clauses._storage if isinstance(clauses, ClauseStorage) else clauses
        self._storage.extend(source)

    def with_literal(self, literal, *, rows=None):
        if rows is None:
            return self._wrap(self._storage.with_literal(literal))
        return self._wrap(self._storage.with_literal(literal, rows))

    def remap(self, segments):
        """Shift variables: each ``(first, shift)`` applies up to the next segment."""
        return self._wrap(self._storage.remap(segments))

    def realize_pending(self, pending, realized, callback, model):
        return self._storage.realize_pending(pending, realized, callback, model)

    def iter_from(self, first):
        return self._storage.iter_from(first)

    def tail(self, first):
        """Return the clauses from position ``first`` on."""
        return self._wrap(self._storage.tail(first))

    def to_lists(self):
        return self._storage.to_lists()

    @property
    def max_var(self):
        return self._storage.max_var


def is_native(clauses) -> bool:
    """Whether native solvers can read these clauses directly, as int32 arrays."""
    return isinstance(clauses, ClauseStorage) and clauses.max_var < 2**31


def to_cnf(clauses):
    from hermax.formula import CNF

    result = CNF()
    result.clauses = clauses
    result.nv = clauses.max_var
    return result


def to_wcnf(clauses):
    from hermax.formula import WCNF

    result = WCNF()
    result.hard = clauses
    result.nv = clauses.max_var
    return result

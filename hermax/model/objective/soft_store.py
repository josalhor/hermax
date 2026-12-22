"""Append-only soft rows with stable one-based IDs and lazy deduplication."""

from collections.abc import Mapping


class _IDIndex(Mapping):
    __slots__ = ("_store",)

    def __init__(self, store):
        self._store = store

    def __len__(self):
        return len(self._store.rows)

    def __iter__(self):
        return iter(self._store.ids)

    def __getitem__(self, sid):
        # Preserve Python dict integer-key equality for integral numeric keys.
        # The public/internal ID contract is int; reject nonintegral keys.
        try:
            index = int(sid) - 1
        except (ValueError, TypeError, OverflowError):
            raise KeyError(sid) from None
        if sid != index + 1 or not 0 <= index < len(self._store.rows):
            raise KeyError(sid)
        return index


class SoftConstraintStore:
    __slots__ = (
        "rows",
        "raw_weights",
        "next_group_id",
        "_first_by_signature",
        "_active_count",
        "_active_ids",
    )

    def __init__(self):
        self.rows = []
        self.raw_weights = []
        self.next_group_id = 1
        self._first_by_signature = None
        self._active_count = 0
        self._active_ids = None

    @property
    def has_active(self):
        return self._active_count != 0

    def active_ids(self):
        """Snapshot positive-weight IDs in their original insertion order.

        Only sparse objectives need an index. Dense objectives can enumerate
        the rows directly, without retaining a second entry per soft row.
        """
        n = len(self.rows)
        count = self._active_count
        if not count:
            # After clear(), the empty active set is known without scanning
            # history. Keep it ready for the next small replacement.
            self._active_ids = set() if n else None
            return ()
        if count * 2 >= n:
            self._active_ids = None
            if count == n:
                return self.ids
            return [sid for sid, (weight, _) in enumerate(self.rows, 1) if weight > 0]
        if self._active_ids is None:
            self._active_ids = {sid for sid, (weight, _) in enumerate(self.rows, 1) if weight > 0}
        return sorted(self._active_ids)

    @property
    def ids(self):
        return range(1, len(self.rows) + 1)

    @property
    def id_to_index(self):
        # Temporary diagnostic/read-only adapter. Hot paths use index_of.
        return _IDIndex(self)

    @property
    def next_id(self):
        return len(self.rows) + 1

    def index_of(self, sid):
        if type(sid) is int:
            if 1 <= sid <= len(self.rows):
                return sid - 1
            raise KeyError(sid)
        return _IDIndex(self)[sid]

    def contains(self, sid):
        if type(sid) is int:
            return 1 <= sid <= len(self.rows)
        return sid in self.id_to_index

    @staticmethod
    def signature(clause):
        return tuple(sorted(set(int(x) for x in clause)))

    def new_group(self):
        gid = self.next_group_id
        self.next_group_id += 1
        return gid

    def append(self, weight, clause_dims, *, raw_weight=None):
        # Match V1 insertion order, including disabled rows and first-match index.
        clause_dims = tuple(clause_dims)
        signature = self.signature(clause_dims) if self._first_by_signature is not None else None
        sid = len(self.rows) + 1
        self.rows.append((weight, clause_dims))
        self._active_count += int(weight > 0)
        if weight > 0 and self._active_ids is not None:
            self._active_ids.add(sid)
        self.raw_weights.append(weight if raw_weight is None else raw_weight)
        if signature is not None:
            self._first_by_signature.setdefault(signature, sid)
        return sid

    def find_first(self, clause):
        index = self._first_by_signature
        if index is None:
            index = {}
            for sid, (_, old) in enumerate(self.rows, 1):
                index.setdefault(self.signature(old), sid)
            self._first_by_signature = index
        return index.get(self.signature(clause))

    def set_weight(self, sid, weight):
        idx = self.index_of(sid)
        old, clause = self.rows[idx]
        self.rows[idx] = (weight, clause)
        self._active_count += int(weight > 0) - int(old > 0)
        if self._active_ids is not None:
            if weight > 0:
                self._active_ids.add(idx + 1)
            else:
                self._active_ids.discard(idx + 1)

    def check_invariants(self):
        assert len(self.raw_weights) == len(self.rows)
        assert self._active_count == sum(weight > 0 for weight, _ in self.rows)
        if self._active_ids is not None:
            assert self._active_ids == {sid for sid, (w, _) in enumerate(self.rows, 1) if w > 0}
        if self._first_by_signature is not None:
            expected = {}
            for sid, (_, clause) in enumerate(self.rows, 1):
                expected.setdefault(self.signature(clause), sid)
            assert self._first_by_signature == expected

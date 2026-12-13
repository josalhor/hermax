"""Append-only soft rows with stable one-based IDs and lazy deduplication."""
from collections.abc import Mapping


class _IDIndex(Mapping):
    __slots__ = ('_store',)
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
    __slots__ = ('rows', 'group_to_ids', 'id_to_group', 'raw_by_id',
                 'next_group_id', '_first_by_signature')

    def __init__(self):
        self.rows = []
        self.group_to_ids = {}
        self.id_to_group = {}
        self.raw_by_id = {}
        self.next_group_id = 1
        self._first_by_signature = None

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
        self.group_to_ids[gid] = []
        return gid

    def append(self, weight, clause_dims, *, group_id=None, raw_weight=None):
        # Match V1 insertion order, including disabled rows and first-match index.
        clause_dims = tuple(clause_dims)
        gid = int(group_id) if group_id is not None else None
        signature = self.signature(clause_dims) if self._first_by_signature is not None else None
        sid = len(self.rows) + 1
        self.rows.append((weight, clause_dims))
        self.raw_by_id[sid] = weight if raw_weight is None else raw_weight
        if gid is not None:
            self.group_to_ids.setdefault(gid, []).append(sid)
            self.id_to_group[sid] = gid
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

    def attach_existing(self, gid, sid):
        if gid is not None:
            ids = self.group_to_ids.setdefault(int(gid), [])
            if sid not in ids:
                ids.append(sid)

    def set_weight(self, sid, weight):
        idx = self.index_of(sid)
        self.rows[idx] = (weight, self.rows[idx][1])

    def check_invariants(self):
        assert set(self.raw_by_id) == set(self.ids)
        for gid, ids in self.group_to_ids.items():
            assert all(self.contains(sid) for sid in ids)
        for sid, gid in self.id_to_group.items():
            assert sid in self.group_to_ids[gid]
        if self._first_by_signature is not None:
            expected = {}
            for sid, (_, clause) in enumerate(self.rows, 1):
                expected.setdefault(self.signature(clause), sid)
            assert self._first_by_signature == expected

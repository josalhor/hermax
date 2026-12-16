"""Shared signed-literal structural facts and projection.

Model facts have canonical group keys; batch-local facts retain the
caller's order and multiplicity. Neither projection nor batch extension
publishes new facts to the model.
"""

from collections import defaultdict


class FactGroups:
    def __init__(self, groups=()):
        self.groups = {}
        self._by_lit = defaultdict(dict)
        self._next = 0
        for group in groups:
            self.add(group)

    def __iter__(self):
        return iter(self.groups.values())

    def __bool__(self):
        return bool(self.groups)

    def add(self, group, key=None):
        order = self._next
        if key is None:
            key = order
        if key in self.groups:
            return
        self._next += 1
        group = tuple(group)
        self.groups[key] = group
        for lit in group:
            self._by_lit[lit][key] = order

    def discard(self, key):
        group = self.groups.pop(key, None)
        if group is None:
            return
        for lit in set(group):
            refs = self._by_lit[lit]
            del refs[key]
            if not refs:
                del self._by_lit[lit]

    def has_member(self, literal):
        return literal in self._by_lit

    def containing(self, literal):
        """Yield full groups incident to this signed literal, in insertion order."""
        for key in self._by_lit.get(literal, ()):
            yield self.groups[key]

    def project(self, support):
        candidates = {}
        for lit in support:
            candidates.update(self._by_lit.get(lit, ()))
        for key in sorted(candidates, key=candidates.__getitem__):
            group = self.groups[key]
            overlap = [lit for lit in group if lit in support]
            if len(overlap) > 1:
                yield overlap, len(overlap) == len(group)


class StructureFacts:
    def __init__(self, amo=(), eo=()):
        self.amo = amo if isinstance(amo, FactGroups) else FactGroups(amo)
        self.eo = eo if isinstance(eo, FactGroups) else FactGroups(eo)

    def register(self, group, *, exactly_one=False):
        group = tuple(dict.fromkeys(map(int, group)))
        if len(group) < 2:
            return
        key = tuple(sorted(group))
        if exactly_one:
            self.amo.discard(key)
            self.eo.add(group, key)
        elif key not in self.eo.groups:
            self.amo.add(group, key)

    def project(self, lits, local=None):
        support = set(lits)
        amo = [group for group, _ in self.amo.project(support)]
        eo = []
        if local is not None:
            amo.extend(group for group, _ in local.amo.project(support))
        for collection in (self.eo,) if local is None else (self.eo, local.eo):
            for group, complete in collection.project(support):
                (eo if complete else amo).append(group)
        return amo, eo

    def has_overlap(self, lits):
        support = set(lits)
        return any(
            next(groups.project(support), None) is not None for groups in (self.amo, self.eo)
        )

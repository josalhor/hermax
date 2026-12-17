"""Shared signed-literal structural facts and projection.

Model facts have canonical group keys; batch-local facts retain the
caller's order and multiplicity. Neither projection nor batch extension
publishes new facts to the model.
"""

from collections import defaultdict


class FactGroups:
    def __init__(self, groups=()):
        self.groups = {}
        self._order_by_key = {}
        self._by_lit = defaultdict(dict)
        self._next = 0
        self._has_duplicates = False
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
        self._order_by_key[key] = order
        # Canonical keys can be entire tuples of literals. Hash them once
        # per group operation, not once per incident literal. The integer
        # order is a stable local handle, including after deletion.
        for lit in group:
            refs = self._by_lit[lit]
            if order in refs:
                self._has_duplicates = True
            refs[order] = group

    def discard(self, key):
        group = self.groups.pop(key, None)
        if group is None:
            return
        order = self._order_by_key.pop(key)
        for lit in set(group):
            refs = self._by_lit[lit]
            del refs[order]
            if not refs:
                del self._by_lit[lit]

    def has_member(self, literal):
        return literal in self._by_lit

    def containing(self, literal):
        """Yield full groups incident to this signed literal, in insertion order."""
        yield from self._by_lit.get(literal, {}).values()

    def project(self, support):
        candidates = {}
        if self._has_duplicates:
            # Batch-local facts may contain repeated occurrences of a literal.
            # Preserve the original multiplicity and selection semantics.
            for lit in support:
                candidates.update(self._by_lit.get(lit, ()))
        else:
            # A useful projection must meet at least two incidence lists.
            # For sparse queries, skip the largest: membership tests suffice for
            # groups also reached from another literal. This avoids scanning
            # a popular historical flag for every unrelated new comparison.
            indexes = [self._by_lit[lit] for lit in support if lit in self._by_lit]
            if len(indexes) < 2:
                return
            largest = max(range(len(indexes)), key=lambda i: len(indexes[i]))
            hub = indexes.pop(largest)
            # Dense queries already visit most groups multiple times. Keep
            # the fast dictionary-union path there rather than doing a Python
            # membership test for every incidence.
            if sum(map(len, indexes)) >= 2 * len(self.groups):
                candidates.update(hub)
                for refs in indexes:
                    candidates.update(refs)
            else:
                seen = set()
                for refs in indexes:
                    for key, group in refs.items():
                        if key in hub or key in seen:
                            candidates[key] = group
                        else:
                            seen.add(key)
        for key in sorted(candidates):
            group = candidates[key]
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

    def disjoint_mutex_partition(self, lits, equality_owners, *, work=4096):
        """Cheap partition of signed inputs into certified at-most-one groups.

        Distinct values of one exact integer owner are mutually exclusive.
        Two aliases of the *same* value are not. Existing permanent AMO/EO
        facts can supply further disjoint subsets; no new facts are emitted.
        Stop after a bounded amount of incidence work, retaining valid groups.
        """
        if len(lits) > work or len({abs(lit) for lit in lits}) != len(lits):
            return ()
        by_owner = defaultdict(dict)
        for lit in lits:
            got = equality_owners.get(lit)
            if got is not None:
                owner, value = got
                by_owner[id(owner)].setdefault(value, lit)
        groups = [tuple(values.values()) for values in by_owner.values() if len(values) > 1]
        used = {lit for group in groups for lit in group}
        remaining = set(lits) - used
        work -= len(lits)
        seen = set()
        for collection in (self.eo, self.amo):
            for lit in lits:
                if work <= 0:
                    break
                if lit not in remaining:
                    continue
                for group in collection.containing(lit):
                    work -= 1
                    if work <= 0:
                        break
                    key = id(group)
                    if key in seen:
                        continue
                    seen.add(key)
                    if len(group) > work:
                        work = 0
                        break
                    work -= len(group)
                    kept = tuple(dict.fromkeys(x for x in group if x in remaining))
                    if len(kept) > 1:
                        groups.append(kept)
                        remaining.difference_update(kept)
        if not groups:
            return ()
        return tuple(groups) + tuple((lit,) for lit in lits if lit in remaining)

    def has_overlap(self, lits):
        support = set(lits)
        return any(
            next(groups.project(support), None) is not None for groups in (self.amo, self.eo)
        )

"""Bounded, scoped metadata for hard guarded affine definitions.

The index owns only committed premises. A selection overlays the current batch
without mutating that index. A cap exit drops analysis, never enforcement.
"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import chain

from .engine import Exhausted, Row


@dataclass(frozen=True, slots=True)
class GuardedRow:
    guards: tuple
    row: Row


@dataclass(frozen=True, slots=True)
class Selection:
    groups: tuple
    rows: tuple
    work: int
    exhausted: bool


def valid_partition(group):
    """Distinct Boolean owners, or both polarities of one Boolean owner.

    For distinct owners, exactly-one must be supplied by trusted metadata.
    A complementary pair needs no additional premise.
    """
    if len(group) < 2 or any(g is None or g[1] not in (0, 1) for g in group):
        return False
    if len({i for i, _ in group}) == len(group):
        return True
    return len(group) == 2 and group[0][0] == group[1][0] and group[0][1] != group[1][1]


class PendingGuarded:
    """Read-only after a complete batch intake; never committed to history."""

    def __init__(self):
        self.local = GuardedIndex()
        self.atoms = set()
        self.work = 0
        self.complete = False

    def add_hard(self, row):
        self.atoms.update(i for i, _ in row.a)
        self.work += 1 + len(row.a)

    def add_guarded(self, guard, row):
        self.local.record(guard, row)
        self.work += 1 + len(row.a)


class GuardedIndex:
    def __init__(self):
        self.rows = []
        self._seen = set()
        self._by_guard = defaultdict(list)
        self._by_atom = defaultdict(list)

    def record(self, guard, row):
        item = GuardedRow((guard,), row)
        if item in self._seen:
            return
        self._seen.add(item)
        self.rows.append(item)
        self._by_guard[guard].append(item)
        for atom, _ in row.a:
            self._by_atom[atom].append(item)

    def select(self, entries, groups_for, resolve, *, work, pending=None):
        """Select complete EO families incident to the batch, without global scans.

        ``groups_for`` yields trusted full signed-literal groups containing a
        semantic guard. ``resolve`` maps a signed literal to an existing guard
        or None. Neither callback may introduce permanent facts.
        """
        reuse = pending is not None and pending.complete and pending.work <= work
        local = pending.local if reuse else GuardedIndex()
        seeds = set(local._by_guard) if reuse else set()
        atoms = pending.atoms if reuse else set()
        groups = []
        rows = {}
        seen_groups = set()
        used = pending.work if reuse else 0
        exhausted = False

        def tick(n=1):
            nonlocal used
            if used + n > work:
                raise Exhausted
            used += n

        try:
            if not reuse:
                for entry in entries:
                    if not entry.hard and entry.guard is None:
                        continue
                    tick(1 + len(entry.row.a))
                    if entry.guard is not None:
                        local.record(entry.guard, entry.row)
                        seeds.add(entry.guard)
                    if entry.hard:
                        atoms.update(i for i, _ in entry.row.a)
            # Keep current-batch seeds even if a large historical component
            # reaches the cap. This also handles a completed group in eager mode.
            for atom in sorted(atoms):
                for item in chain(local._by_atom.get(atom, ()), self._by_atom.get(atom, ())):
                    if used >= work // 2:
                        break
                    tick()
                    seeds.add(item.guards[0])
                if used >= work // 2:
                    break
            for guard in sorted(seeds):
                def candidates():
                    for raw in groups_for(guard):
                        tick(1 + len(raw))
                        yield tuple(resolve(lit) for lit in raw)
                    opposite = (guard[0], 1 - guard[1])
                    if opposite in local._by_guard or opposite in self._by_guard:
                        tick(3)
                        yield ((guard[0], 0), (guard[0], 1))

                for group in candidates():
                    if not valid_partition(group):
                        continue
                    key = frozenset(group)
                    if key in seen_groups:
                        continue
                    seen_groups.add(key)
                    cases = []
                    for g in group:
                        if g not in local._by_guard and g not in self._by_guard:
                            break
                        for item in chain(local._by_guard.get(g, ()), self._by_guard.get(g, ())):
                            tick(1 + len(item.row.a))
                            cases.append(item)
                    else:
                        groups.append(group)
                        rows.update((item, None) for item in cases)
        except Exhausted:
            exhausted = True
        return Selection(tuple(groups), tuple(rows), used, exhausted)

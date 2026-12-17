"""Guarded affine relations: intake, scoped queries and certified cuts.

The index owns only committed premises. A selection overlays the current batch
without mutating that index. A cap exit drops analysis, never enforcement.
"""

from dataclasses import dataclass
from itertools import chain
from collections import ChainMap, Counter, defaultdict
from math import gcd
from functools import partial

from .engine import Row, Domain, range_bounds, record_row
from .kernels import (
    Budget,
    Exhausted,
    Incidence,
    difference_edges,
    DifferenceGraph,
    activity,
    ceildiv,
    covers_bounds,
    combine_terms,
    isolate,
    linear_congruence,
)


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


def graph_candidate(row):
    # Zero-offset copies already have their own affine partition path.
    return (not row.eq or row.lo != 0) and bool(tuple(difference_edges(row)))


def conditional_graph(engine, cases, meter):
    """Private difference graph overlays; only complete certificates escape.

    A single assumed guard can close a negative cycle with hard edges, or
    make an already active difference component tighter. Never publish a
    conditional distance as an unconditional row.
    """
    domains = engine.d
    if not cases.graph_guards:
        return
    try:
        hard = Incidence()
        for r in engine.rows.values():
            meter.tick(1 + len(r.a))
            for edge in difference_edges(r):
                hard.add(edge, edge[:2])
        queue = list(cases.graph_guards)
        visited = set()
        for i, v in queue:
            visited.add((i, v))
            if not domains[i].contains(v):
                continue
            edges = []
            for row in cases.cases((i, v)):
                meter.tick(1 + len(row.a))
                edges.extend(difference_edges(row))
            # Visit only the hard difference components touched by this
            # branch. Other components cannot help certify this guard.
            members = list(dict.fromkeys([i, *(j for e in edges for j in e[:2])]))
            seen = set(members)
            component = set(edges)
            complete = True
            for j in members:
                if len(members) > 128 or len(component) > 512:
                    complete = False
                    break
                for edge in hard.incident(j):
                    meter.tick()
                    component.add(edge)
                    for k in edge[:2]:
                        if k not in seen:
                            seen.add(k)
                            members.append(k)
            if not complete or len(component) > 512:
                continue
            meter.tick(1 + len(component) + len(members))
            ren = {j: k for k, j in enumerate(members)}
            trial = [domains[j] for j in members]
            trial[ren[i]] = trial[ren[i]].intersect(v, v)
            graph = DifferenceGraph(
                trial, ((ren[a], ren[b], w) for a, b, w in sorted(component)), meter
            )
            active = domains[i].size == 1
            narrowed, bad = graph.bounds(feasibility_only=not active)
            if bad:
                d = domains[i].intersect(1 - v, 1 - v)
                if d is None:
                    engine.fail("conditional graph")
                    return
                engine.set_domain(i, 1 - v, 1 - v, why="conditional graph")
                # A previously examined alternative is now unconditional.
                # A Boolean can be fixed only once, so this queue is bounded.
                if (i, 1 - v) in visited:
                    queue.append((i, 1 - v))
            elif active:
                for j, d in zip(members, narrowed):
                    engine.set_domain(j, d.lo, d.hi, why="conditional graph")
    except Exhausted:
        pass
    return


class GuardedBatch:
    """One private intake for affine cuts and selection of guarded relations.

    The committed index is never mutated. A partial batch is not reusable.
    """

    def __init__(self):
        self.local = GuardedIndex()
        self.atoms = set()
        self.work = 0
        self.complete = False
        self.hard = []
        self.hard_set = set()
        self.ranges = {}
        self.copies = ()
        self.targets = defaultdict(dict)

    def add_hard(self, row):
        self.atoms.update(i for i, _ in row.a)
        self.work += 1 + len(row.a)
        if row not in self.hard_set:
            self.hard.append(row)
            self.hard_set.add(row)
            record_row(self.ranges, row)

    def add(self, row, guard=None):
        if guard is None:
            self.add_hard(row)
        else:
            self.local.record(guard, row)
            self.work += 1 + len(row.a)

    def recognize_copies(self, integers, booleans, budget):
        """Exact complementary affine definitions, restricted to gated copies."""
        copies = {}
        for item in self.local.rows:
            row, guard = item.row, item.guards[0]
            if (
                guard[0] not in booleans
                or guard[0] in integers
                or not row.eq
                or row.lo != 0
                or len(row.a) != 2
            ):
                continue
            (i, a), (j, b) = row.a
            if i not in integers or j not in integers or a != -b or not a:
                continue
            budget.tick(2)
            opposite = (guard[0], 1 - guard[1])
            for source, target in ((i, j), (j, i)):
                if self.local.has(opposite, Row.make({target: 1}, 0, 0)):
                    copies[source, target, guard] = None
                    self.targets[source].setdefault(guard, target)
        self.copies = tuple(copies)


class GuardedIndex:
    def __init__(self):
        self.index = Incidence()
        self.rows = self.index.items
        self.graph_guards = {}

    def record(self, guard, row):
        self.index.add(GuardedRow((guard,), row), (guard, *(i for i, _ in row.a)))
        if graph_candidate(row):
            self.graph_guards[guard] = None

    def has(self, guard, row):
        return GuardedRow((guard,), row) in self.index.keys

    def cases(self, guard):
        return (item.row for item in self.index.incident(guard))

    @classmethod
    def from_rows(cls, rows, meter):
        """One bounded private index for all inference kernels."""
        index = cls()
        for item in rows:
            if not meter.charge(1 + len(item.guards) + len(item.row.a)):
                meter.exhausted = True
                break
            if len(item.guards) == 1:
                index.record(item.guards[0], item.row)
        return index

    def select(self, entries, groups_for, resolve, *, work, pending=None):
        """Select complete EO families incident to the batch, without global scans.

        ``groups_for`` yields trusted full signed-literal groups containing a
        semantic guard. ``resolve`` maps a signed literal to an existing guard
        or None. Neither callback may introduce permanent facts.
        """
        reuse = pending is not None and pending.complete and pending.work <= work
        intake = pending if reuse else GuardedBatch()
        local = intake.local
        groups, rows, seen_groups = [], {}, set()
        budget = Budget(work, intake.work)

        try:
            if not reuse:
                for entry in entries:
                    if entry.hard or entry.guard is not None:
                        budget.tick(1 + len(entry.row.a))
                        intake.add(entry.row, entry.guard)
            seeds = {k for k in local.index.by_atom if isinstance(k, tuple)}
            # Keep current-batch seeds even if a large historical component
            # reaches the cap. This also handles a completed group in eager mode.
            for atom in sorted(intake.atoms):
                for item in chain(local.index.incident(atom), self.index.incident(atom)):
                    if budget.work >= work // 2:
                        break
                    budget.tick()
                    seeds.add(item.guards[0])
                if budget.work >= work // 2:
                    break

            def collect(guard, graph=False):
                for item in chain(local.index.incident(guard), self.index.incident(guard)):
                    if graph and item in rows:
                        continue
                    budget.tick(1 + len(item.row.a))
                    if not graph or tuple(difference_edges(item.row)):
                        yield item

            for guard in sorted(seeds):

                def candidates():
                    for raw in groups_for(guard):
                        budget.tick(1 + len(raw))
                        yield tuple(resolve(lit) for lit in raw)
                    opposite = (guard[0], 1 - guard[1])
                    if opposite in local.index.by_atom or opposite in self.index.by_atom:
                        budget.tick(3)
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
                        if g not in local.index.by_atom and g not in self.index.by_atom:
                            break
                        cases.extend(collect(g))
                    else:
                        groups.append(group)
                        rows.update((item, None) for item in cases)
            for guard in sorted(
                g for g in seeds if g in local.graph_guards or g in self.graph_guards
            ):
                rows.update(dict.fromkeys(list(collect(guard, graph=True))))
        except Exhausted:
            pass
        return Selection(tuple(groups), tuple(rows), budget.work, budget.exhausted)


def gate_form(gates):
    """Expand sum(weight * [g == active]) into signed terms and offset."""
    return (
        [(g, a if active else -a) for g, active, a in gates],
        sum(a for _, active, a in gates if not active),
    )


def gated_row(terms, gates, lo=None, hi=None):
    """Bound an expression minus a weighted sum of activation literals."""
    flags, offset = gate_form(gates)
    return Row.make(
        [*terms, *((g, -a) for g, a in flags)],
        None if lo is None else lo + offset,
        None if hi is None else hi + offset,
    )


def flag_signature(terms):
    return Row.make(terms).a, terms[0][1] > 0, gcd(*(a for _, a in terms))


def flag_upper(known, signature):
    form, positive, scale = signature
    lo, hi = range_bounds(known, form)
    bound = hi if positive else None if lo is None else -lo
    return None if bound is None else scale * bound


def candidate_keys(owners, mapping):
    """Candidate columns shared by every owner; scan the smallest index."""
    if not all(i in mapping for i in owners):
        return ()
    return sorted(mapping[min(owners, key=lambda i: len(mapping[i]))])


def activation_count(known, gates):
    flags = sorted((i, 1 if active else -1) for i, active, _ in gates)
    if not flags or len({i for i, _ in flags}) != len(flags):
        return None
    count = flag_upper(known, flag_signature(flags))
    return None if count is None else count + sum(a < 0 for _, a in flags)


def activation_upper(known, gates, count=None):
    """Bound a weighted sum of signed activations, optionally under a cap."""
    terms, offset = gate_form(gates)
    co = sorted(combine_terms(terms).items())
    upper = offset + sum(max(0, a) for _, a in co)
    if co:
        ceiling = flag_upper(known, flag_signature(co))
        if ceiling is not None:
            upper = min(upper, ceiling + offset)
    if count is None:
        count = activation_count(known, gates)
    if count is not None:
        upper = min(upper, sum(sorted((w for _, _, w in gates), reverse=True)[: max(0, count)]))
    return max(0, upper)


def prepare_batch(entries, integers, booleans, work, *, pending=None):
    """Complete one bounded intake; incomplete overlays are never reused."""
    if isinstance(entries, GuardedBatch):
        return entries, 0
    batch = pending if pending is not None else GuardedBatch()
    budget = Budget(work)
    try:
        for e in entries:
            budget.tick(1 + len(e.row.a))
            if e.hard or e.guard is not None:
                batch.add(e.row, e.guard)
        batch.recognize_copies(integers, booleans, budget)
    except Exhausted:
        return None, budget.work
    batch.complete = True
    return batch, budget.work


def gated_conservation(entries, integer_ids, boolean_ids, *, work=30000, cap=64):
    """Infer sum(a_i * y_i) = k*g from sum(a_i*x_i) = k and
    g -> y_i=x_i, not g -> y_i=0 (also for complemented g).

    Every output is a consequence of the premises in both Boolean cases.
    Return only complete rows; a budget exit never produces a partial sum.
    """
    batch, used = prepare_batch(entries, integer_ids, boolean_ids, work)
    if batch is None:
        return (), used
    equalities, known = [], set()
    budget = Budget(work, used)

    for r in batch.hard:
        if not budget.charge(1 + len(r.a)):
            return (), budget.work
        if (
            r.eq
            and 2 <= len(r.a) <= 32
            and all(i in integer_ids and 0 < abs(a) <= 16 for i, a in r.a)
            and abs(r.lo) <= 4096
        ):
            equalities.append(r)
    if not budget.charge(len(batch.copies)):
        return (), budget.work
    mappings = batch.targets

    result = []
    for r in equalities:
        if len(result) >= cap:
            break
        # The smallest index is the cheapest candidate set to intersect.
        for guard in candidate_keys([i for i, _ in r.a], mappings):
            if not budget.charge(len(r.a) + 1):
                return tuple(result), budget.work
            if not all(guard in mappings.get(i, ()) for i, _ in r.a):
                continue
            targets = [(mappings[i][guard], a) for i, a in r.a]
            candidate = gated_row(targets, [(guard[0], guard[1], r.lo)], 0, 0)
            if candidate not in batch.hard_set and candidate not in known:
                known.add(candidate)
                result.append(candidate)
                if len(result) >= cap:
                    break
    return tuple(result), budget.work


def project_demands(entries, domains, integers, booleans, *, work=30000, cap=16, _index=None):
    """Return (row, kind) pairs and scan work for a permanent hard batch."""
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None:
        return (), used
    demands, capacities = [], set()
    known = ChainMap({}, batch.ranges)
    index = _index if _index is not None else ProjectionIndex(batch, domains, integers, booleans)
    budget = Budget(work, used)

    for r in batch.hard:
        if not budget.charge(8 * (1 + len(r.a))):
            return (), budget.work
        if (
            r.lo is not None
            and r.lo > 0
            and 2 <= len(r.a) <= 128
            and all(a > 0 and index.nonnegative(i) for i, a in r.a)
        ):
            demands.append(r)
        if not 2 <= len(r.a) <= 129:
            continue
        upper_side = index.upper(r)
        if upper_side is None:
            continue
        terms, flags, upper = upper_side
        if len(flags) != 1:
            continue
        g, a = flags[0]
        if (a > 0 and upper == 0) or (a < 0 and upper == -a):
            capacities.add((terms, g, a > 0, abs(a)))

    out = []

    def emit(row, kind, *, gate=None):
        if len(out) >= cap or not 1 <= len(row.a) <= 16:
            return
        if any(abs(a) > (256 if i == gate else 16) for i, a in row.a):
            return  # Do not add a new expensive weighted encoding.
        if not covers_bounds(*activity(row.a, domains), row.lo, row.hi) and record_row(known, row):
            out.append((row, kind))

    # Project connected groups of demand rows onto their capacity flags.
    # Use a unique capacity owner for each demand variable. For each group,
    # ceil(max(demand coefficient / capacity coefficient)) is a valid scale.
    owners = {}
    groups = sorted(capacities)
    for k, (terms, _, _, _) in enumerate(groups):
        for i, a in terms:
            owners[i] = None if i in owners else (k, a)
    incident = defaultdict(list)
    eligible = []
    for r in demands:
        if all(owners.get(i) is not None for i, _ in r.a):
            keys = {owners[i][0] for i, _ in r.a}
            k = len(eligible)
            eligible.append((r, keys))
            for key in keys:
                incident[key].append(k)
    visited, seen_groups = set(), set()
    for start in range(len(eligible)):
        if start in visited or len(out) >= cap:
            continue
        stack = [start]
        visited.add(start)
        total, bound = defaultdict(int), 0
        while stack:
            r, keys = eligible[stack.pop()]
            bound += r.lo
            for i, a in r.a:
                total[i] += a
            for key in keys - seen_groups:
                seen_groups.add(key)
                for j in incident[key]:
                    if j not in visited:
                        visited.add(j)
                        stack.append(j)
        scales = defaultdict(int)
        for i, a in total.items():
            k, c = owners[i]
            scales[k] = max(scales[k], ceildiv(a, c))
        gates = [(groups[k][1], groups[k][2], scale * groups[k][3]) for k, scale in scales.items()]
        terms, constant = gate_form(gates)
        if len({g for g, _ in terms}) < len(total):
            emit(Row.make(terms, lo=bound - constant), "capacity_demand")

        # A hard cardinality cap also bounds the capacity of the OTHER
        # active groups. Condition on this group being active, then subtract
        # the largest k-1 remaining scaled capacities from total demand.
        # Distinct gates are required: counting groups is otherwise invalid.
        if not 2 <= len(scales) <= 16 or len(out) >= cap:
            continue
        cost = 4 * len(gates) ** 2 + sum(len(groups[k][0]) for k in scales)
        if not budget.charge(cost):
            continue
        count = activation_count(known, gates)
        if count is None or not 1 <= count < len(gates):
            continue
        for k, scale in scales.items():
            terms_k, g, active, capacity = groups[k]
            if (
                len(terms_k) > 15
                or any(a != 1 for _, a in terms_k)
                or sum(domains[i].hi - domains[i].lo for i, _ in terms_k) > 512
            ):
                continue
            other = [
                (groups[j][1], groups[j][2], s * groups[j][3]) for j, s in scales.items() if j != k
            ]
            minimum = ceildiv(bound - activation_upper(known, other, count - 1), scale)
            if not 0 < minimum <= min(capacity, 256):
                continue
            emit(gated_row(terms_k, [(g, active, minimum)], lo=0), "capacity_minimum_load", gate=g)

    # For exact y = g*x, with x nonnegative, y <= x. Replace all gated
    # copies in a covering row by their sources, then coalesce coefficients.
    try:
        index.copies(budget)
    except Exhausted:
        return tuple(out), budget.work
    for r in demands:
        if len(out) >= cap:
            break
        groups = index.factor(r.a, complete=True)
        if groups is not None and 2 * len(groups) <= len(r.a):
            if not budget.charge(sum(1 + len(weights) ** 2 for weights in groups.values())):
                break
            emit(
                Row.make(
                    [
                        (
                            i,
                            min(
                                activation_upper(
                                    known, [(g, active, a) for (g, active), a in weights.items()]
                                ),
                                r.lo,
                            ),
                        )
                        for i, weights in groups.items()
                    ],
                    lo=r.lo,
                ),
                "gated_copy_demand",
            )
    return tuple(out), budget.work


class ProjectionIndex:
    """Batch-local structural index; never stores scoped numerical bounds.

    The batch is append-only, with fixed domain and type inputs for this index.
    A completed prefix survives added rows and temporary range overlays.
    """

    def __init__(self, batch, domains, integers, booleans):
        self.batch = batch
        self.domains = domains
        self.integers = integers
        self.booleans = booleans
        self.mapping = None
        self._upper = {}
        self.layouts = []
        self.products = []
        self.relevant = defaultdict(int)
        self.cursor = 0

    def nonnegative(self, i):
        return i in self.integers and self.domains[i].lo >= 0

    def copies(self, budget):
        if self.mapping is None:
            budget.tick(len(self.batch.copies))
            mapping = {}
            for source, target, (g, active) in self.batch.copies:
                if self.nonnegative(source) and self.nonnegative(target):
                    mapping.setdefault(target, (source, g, active))
            self.mapping = mapping
        return self.mapping

    def factor(self, terms, *, complete=False):
        """Substitute exact copies, grouping by source and activation.

        With nonnegative terms, unmatched terms can be dropped for a lower
        bound. A complete substitution is required for an upper bound.
        """
        groups = defaultdict(Counter)
        for i, a in terms:
            if i in self.mapping:
                source, g, active = self.mapping[i]
                groups[source][g, active] += a
            elif complete:
                return None
        return groups

    def upper(self, row):
        """One normalized positive-integer upper side, or None.

        Structural cache is local to the immutable batch domain/type context;
        numerical flag bounds are intentionally not cached here.
        """
        if row not in self._upper:
            ints = [(i, a) for i, a in row.a if i in self.integers]
            result = None
            if ints and all(self.domains[i].lo >= 0 for i, _ in ints):
                sign = 1 if ints[0][1] > 0 else -1
                upper = row.hi if sign > 0 else None if row.lo is None else -row.lo
                flags = [(i, -sign * a) for i, a in row.a if i not in self.integers]
                if (
                    upper is not None
                    and all(sign * a > 0 for _, a in ints)
                    and all(i in self.booleans for i, _ in flags)
                ):
                    result = (tuple((i, sign * a) for i, a in ints), flags, upper)
            self._upper[row] = result
        return self._upper[row]

    def refresh(self, work):
        budget = Budget(work)

        try:
            self.copies(budget)
            while self.cursor < len(self.batch.hard):
                r = self.batch.hard[self.cursor]
                budget.tick(3 * len(r.a) + 2)
                layout = (
                    r.eq
                    and r.lo > 0
                    and 2 <= len(r.a) <= 32
                    and all(a == 1 and self.nonnegative(i) for i, a in r.a)
                )
                specs = []
                relevant = None
                side = self.upper(r)
                if side is not None:
                    ints, flags, upper = side
                    flag = None
                    if flags:
                        flag = flag_signature(flags)
                        if 2 <= len(flags) <= 64 and any(abs(a) > 1 for _, a in flag[0]):
                            relevant = flag[:2]
                    for source, weights in self.factor(ints).items():
                        budget.tick(len(weights) + 1)
                        n = len(weights)
                        if not 2 <= n <= 16 or len({g for g, _ in weights}) != n:
                            continue
                        if sorted(weights.values()) != [1 << b for b in range(n)]:
                            continue
                        sig = tuple(sorted((g, active, a) for (g, active), a in weights.items()))
                        specs.append((source, sig, upper, flag))
                # Publish a whole row only after the work charge succeeds.
                if layout:
                    self.layouts.append(r)
                self.products.extend(specs)
                if relevant is not None:
                    self.relevant[relevant] += 1
                self.cursor += 1
        except Exhausted:
            return False, budget.work
        return True, budget.work


def _inverse(index, *, work, cap, cutoff=None):
    """Evaluate the same structural product constraints under one range view."""
    known = ChainMap({}, index.batch.ranges)
    if cutoff is not None:
        record_row(known, cutoff)
    domains = index.domains
    budget = Budget(work)
    out = []

    try:
        bounds = defaultdict(dict)
        for source, sig, upper, flag in index.products:
            budget.tick(1 + len(sig))
            if flag is not None:
                ceiling = flag_upper(known, flag)
                if ceiling is None:
                    continue
                upper += ceiling
            if upper < 0:
                continue
            old = bounds[source].get(sig)
            bounds[source][sig] = upper if old is None else min(old, upper)
        for layout in index.layouts:
            sources = [i for i, _ in layout.a]
            budget.tick(len(sources))
            for sig in candidate_keys(sources, bounds):
                budget.tick(len(sources) + len(sig))
                if not all(sig in bounds[i] for i in sources):
                    continue
                terms, constant = gate_form(sig)
                # production=0 always survives this particular relaxation.
                lo, hi = 0, sum(a for _, _, a in sig)
                limits = [(domains[i].hi, bounds[i][sig]) for i in sources]
                while lo < hi:
                    budget.tick(len(limits))
                    p = (lo + hi + 1) // 2
                    if sum(min(ub, upper // p) for ub, upper in limits) >= layout.lo:
                        lo = p
                    else:
                        hi = p - 1
                if lo == sum(a for _, _, a in sig):
                    continue
                candidate = Row.make(terms, hi=lo - constant)
                if not record_row(known, candidate):
                    continue
                out.append((candidate, "gated_product_upper"))
                if len(out) >= cap:
                    return tuple(out), budget.work
    except Exhausted:
        pass
    return tuple(out), budget.work


def product_bounds(
    entries,
    domains,
    integers,
    booleans,
    *,
    work=30000,
    cap=8,
    _index=None,
    scoped=False,
    cutoff=None,
):
    batch, used = prepare_batch(entries, integers, booleans, work)
    if batch is None or not batch.copies:
        return (), used
    index = _index if _index is not None else ProjectionIndex(batch, domains, integers, booleans)
    complete, spent = index.refresh(work - used)
    used += spent
    if not complete or not index.layouts:
        return (), used
    if not scoped:
        inferred, spent = _inverse(index, work=work - used, cap=cap, cutoff=cutoff)
        return inferred, used + spent
    if not index.products:
        return (), used
    known = batch.ranges
    # At most one scope, shared by every resulting production cut. Pick
    # the form that covers the most printed-quantity constraints.
    for (form, positive), _ in sorted(index.relevant.items(), key=lambda item: (-item[1], item[0])):
        if used + len(form) + 1 > work:
            break
        used += len(form) + 1
        lo, hi = range_bounds(known, form)
        if lo is not None and hi is not None and lo >= hi:
            continue
        mn, mx = activity(form, domains)
        if positive and lo is not None and lo > mn:
            cutoff = Row(form, hi=lo)
        elif not positive and hi is not None and hi < mx:
            cutoff = Row(form, lo=hi)
        else:
            continue
        inferred, spent = _inverse(index, work=work - used, cap=cap, cutoff=cutoff)
        used += spent
        return (((cutoff, tuple(r for r, _ in inferred)),) if inferred else ()), used
    return (), used


def derive_guarded_rows(entries, domains, integers, booleans, committed, *, work, pending=None):
    """Plan bounded guarded deductions, without model or encoder side effects.

    Only accepted unconditional consequences enter the batch. Scoped bounds
    use private overlays. Preserve the existing inference and emission order.
    """
    stats = dict(
        affine_batch_work=0,
        conservation_rows=0,
        conservation_work=0,
        demand_projection_work=0,
        gated_product_work=0,
        conditional_product_work=0,
    )
    counts = Counter()
    batch, stats["affine_batch_work"] = prepare_batch(
        entries,
        integers,
        booleans,
        min(work // 8, 30000),
        pending=pending,
    )
    if batch is None:
        return (), (), stats, counts
    accepted = []

    def accept(row, kind):
        if covers_bounds(*range_bounds(batch.ranges, row.a, committed), row.lo, row.hi):
            return False
        accepted.append((row, kind))
        batch.add_hard(row)
        return True

    rows, stats["conservation_work"] = gated_conservation(
        batch,
        integers,
        booleans,
        work=min(work // 8, 30000),
    )
    for row in rows:
        if accept(row, "gated_conservation"):
            stats["conservation_rows"] += 1
    limit = min(work // 16, 30000)
    index = ProjectionIndex(batch, domains, integers, booleans)
    projected, stats["demand_projection_work"] = project_demands(
        batch,
        domains,
        integers,
        booleans,
        work=limit,
        _index=index,
    )
    products, stats["gated_product_work"] = product_bounds(
        batch,
        domains,
        integers,
        booleans,
        work=limit,
        _index=index,
    )
    for row, kind in (*projected, *products):
        if accept(row, kind):
            counts[kind] += 1
    scopes, stats["conditional_product_work"] = product_bounds(
        batch,
        domains,
        integers,
        booleans,
        work=limit,
        _index=index,
        scoped=True,
    )
    direct = {r for r, _ in products}
    filtered = []
    for cutoff, cuts in scopes:
        cuts = tuple(r for r in cuts if r not in direct)
        if cuts:
            filtered.append((cutoff, cuts))
            counts["conditional_product_cuts"] += len(cuts)
    return tuple(accepted), tuple(filtered), stats, counts


def affine_case(rows, x, y):
    """Compile the local two-column relation once, preferring integral images."""
    terms, definition = [], None
    pair = {x, y}
    for r in rows:
        co = dict(r.a)
        if not co.keys() <= pair:
            continue
        c, d = co.get(x, 0), co.get(y, 0)
        terms.append((c, d, r.lo, r.hi))
        if (
            r.eq
            and d
            and (
                definition is None
                or (definition[0] % definition[1] or definition[2] % definition[1])
                and not c % d
                and not r.lo % d
            )
        ):
            definition = c, d, r.lo
    return definition, tuple(terms)


@dataclass(frozen=True)
class Block:
    variables: tuple  # two non-guard semantic integer IDs
    guards: tuple  # ((Boolean id, active value),...) trusted exact-one
    cases: tuple  # normalized (defining equation, affine intervals), in guard order


@dataclass(frozen=True)
class Result:
    domains: tuple  # exact certified restrictions, not exact feasible sets
    conflict: bool
    stats: dict


@dataclass(frozen=True, slots=True)
class Segment:
    """One integer parameter, two affine images, and a shared exact domain."""

    case: int
    x: tuple
    y: tuple
    rank: Domain

    def form(self, c, d):
        return c * self.x[0] + d * self.y[0], c * self.x[1] + d * self.y[1]

    def bounds(self, c, d):
        k, b = self.form(c, d)
        return tuple(sorted((k * self.rank.lo + b, k * self.rank.hi + b)))

    def with_rank(self, rank):
        if rank is None:
            return None
        return self if rank == self.rank else Segment(self.case, self.x, self.y, rank)

    def restrict(self, c, d, L, U):
        return self.with_rank(self.rank.preimage(*self.form(c, d), L, U))

    def restrict_progressions(self, x, y):
        rank = self.rank
        for (k, b), domain in ((self.x, x), (self.y, y)):
            solution = linear_congruence(k, domain.residue - b, domain.step)
            if solution is None:
                return None
            period, residue = solution
            rank = rank.intersect(step=period, residue=residue)
            if rank is None:
                return None
        return self.with_rank(rank)

    def contains(self, value, which):
        a, b = self.y if which else self.x
        return (
            value == b if not a else (value - b) % a == 0 and self.rank.contains((value - b) // a)
        )


def affine_line(c, d, rhs, domain):
    """Integer solutions of c*x+d*y=rhs, parameterized by x's residue.

    d is nonzero. Return the two affine forms and the parameter's domain.
    A None result means that the equation has no solution in the x hull.
    """
    solution = linear_congruence(c, rhs, abs(d))
    if solution is None:
        return None
    step, residue = solution
    lo, hi = isolate(step, domain.lo - residue, domain.hi - residue)
    if lo > hi:
        return None
    return ((step, residue), (-c * step // d, (rhs - c * residue) // d), Domain(lo, hi))


class Partitions:
    """Private affine relation state. Domains, budget and propagation belong to Engine."""

    def __init__(self, engine, blocks, *, pair_cap=4096, holes=False):
        self.engine = engine
        self.blocks = tuple(blocks)
        self.pair_cap = pair_cap
        self.s = [None] * len(blocks)
        self.holes = holes
        self.neighbors = None
        self.prepared = False
        self._candidates = None
        self._row_epoch = -1

    def _guard_support(self, b):
        required = None
        active = set()
        for k, (i, v) in enumerate(b.guards):
            d = self.engine.d[i]
            if d.contains(v):
                active.add(k)
            if not d.contains(1 - v):
                if required is not None:
                    return set()
                required = k
        return active if required is None else active.intersection((required,))

    def _tight_guards(self, b, ks):
        only = next(iter(ks)) if len(ks) == 1 else None
        for k, (i, a) in enumerate(b.guards):
            if k in ks and only is None:
                continue
            v = a if k == only else 1 - a
            self.engine.set_domain(i, v, v)

    def _validate_block(self, b):
        x, y = b.variables
        ids = {x, y}
        if (
            x == y
            or len(b.cases) != len(b.guards)
            or not valid_partition(b.guards)
            or ids.intersection(i for i, _ in b.guards)
        ):
            raise ValueError("unsupported overlapping partition")
        if any(
            v not in (0, 1) or self.engine.d[i].lo < 0 or self.engine.d[i].hi > 1
            for i, v in b.guards
        ):
            raise ValueError("not Boolean")

    def enum(self, b):
        self._validate_block(b)
        x, y = b.variables
        dx = self.engine.d[x]
        out = []
        eligible = self._guard_support(b)
        for k, (eq, terms) in enumerate(b.cases):
            self.engine.tick(len(terms) + len(b.guards) + 1)
            if k not in eligible:
                continue
            if eq is None:
                return None
            line = affine_line(*eq, dx)
            if line is None:
                continue
            s = Segment(k, *line)
            for c, d, L, U in terms:
                s = s.restrict(c, d, L, U)
                if s is None:
                    break
            if s is not None:
                out.append(s)
        return out

    def bound(self, i, lo, hi, segments=None, which=0):
        d = self.engine.d[i]
        lo = max(lo, d.lo)
        hi = min(hi, d.hi)
        if lo > hi:
            self.engine.fail("affine partition")
            return
        vs = d.small(self.engine.domain_cap) if self.holes and segments is not None else None
        if vs is None:
            self.engine.tick(len(d.vals or ()))
            self.engine.set_domain(i, lo, hi)
        else:
            self.engine.tick(len(vs) * len(segments))
            self.engine.set_domain(
                i,
                lo,
                hi,
                vals=(
                    v for v in vs if lo <= v <= hi and any(s.contains(v, which) for s in segments)
                ),
            )

    def share_progression(self, i, segments, c, d):
        """Smallest progression containing the union of affine images."""
        self.engine.tick(len(segments))
        origin = segments[0].bounds(c, d)[0]
        step = 0
        for s in segments:
            k, b = s.form(c, d)
            step = gcd(step, k * s.rank.lo + b - origin)
            if s.rank.lo != s.rank.hi:
                step = gcd(step, k * s.rank.step)
            if step == 1:
                return
        old = self.engine.d[i]
        self.engine.tick(1 + len(old.vals or ()))
        self.engine.set_domain(i, step=step or 1, residue=origin)
        if self.engine.d[i].step != old.step:
            self.engine.stats["progressions_shared"] += 1

    def local(self, j):
        b = self.blocks[j]
        ss = self.s[j]
        if ss is None:
            return
        x, y = b.variables
        dx, dy = self.engine.d[x], self.engine.d[y]
        out = []
        self.engine.tick(len(ss) * (len(b.guards) + 2))
        eligible = self._guard_support(b)
        for s in ss:
            if s.case not in eligible:
                continue
            lower, upper = s.bounds(1, 0)
            if lower < dx.lo or upper > dx.hi:
                s = s.restrict(1, 0, dx.lo, dx.hi)
            if s is not None:
                lower, upper = s.bounds(0, 1)
                if lower < dy.lo or upper > dy.hi:
                    s = s.restrict(0, 1, dy.lo, dy.hi)
            if s is not None and self.engine.progressions:
                lx, ly = dx, dy
                if lx.step > 1 or ly.step > 1:
                    self.engine.tick(2)
                    restricted = s.restrict_progressions(lx, ly)
                    if restricted != s:
                        self.engine.stats["progression_restrictions"] += 1
                    s = restricted
            if s is not None:
                out.append(s)
        if not self._update_segments(j, out):
            return
        for i, atom in enumerate((x, y)):
            bs = [s.bounds(1 - i, i) for s in out]
            self.bound(atom, min(v[0] for v in bs), max(v[1] for v in bs), out, i)
        if self.engine.progressions and not self.engine.conflict:
            self.share_progression(x, out, 1, 0)
            if not self.engine.conflict:
                self.share_progression(y, out, 0, 1)
        ks = {s.case for s in out}
        self._tight_guards(b, ks)

    def candidates(self):
        # Prioritize cross-row combinations connected by local blocks. No dense
        # all-pairs row generation. Pair cap applies before creating rows.
        inc = defaultdict(list)
        rows = tuple(self.engine.rows.values())
        out = list(rows)
        seen = set(rows)
        pairs = set()
        for j, r in enumerate(rows):
            self.engine.tick(len(r.a) + 1)
            if r.eq:
                for i, a in r.a:
                    inc[i].append(j)
        for b, s in zip(self.blocks, self.s):
            if s is None:
                continue
            x, y = b.variables
            for i in inc[x]:
                for j in inc[y]:
                    self.engine.tick()
                    if i == j:
                        continue
                    k = tuple(sorted((i, j)))
                    if k in pairs:
                        continue
                    if len(pairs) >= self.pair_cap:
                        return out
                    pairs.add(k)
                    a, c = (rows[t] for t in k)
                    for sign in (-1, 1):
                        self.engine.tick(len(a.a) + len(c.a))
                        rhs = a.lo + sign * c.lo
                        r = Row.make(list(a.a) + [(z, v * sign) for z, v in c.a], rhs, rhs)
                        if r not in seen:
                            out.append(r)
                            seen.add(r)
        self.engine.stats["row_pairs"] = len(pairs)
        return out

    def _matching_block(self, x, co, used):
        nb = self.neighbors.get(x, {})
        scan = nb.keys() if len(nb) < len(co) else co.keys()
        for y in scan:
            self.engine.tick()
            if y not in used and y in nb and y in co:
                return nb[y]
        return None

    def _restrict_block(self, j, vals, L, U):
        ss = self.s[j]
        self.engine.tick(len(ss))
        out = [v for s in ss if (v := s.restrict(*vals, L, U)) is not None]
        self._update_segments(j, out)

    def _update_segments(self, j, out):
        if not out:
            self.engine.fail("affine partition")
            return False
        if out != self.s[j]:
            self.s[j] = out
            self.engine.version += 1
            self.engine.stats["segments_tightened"] += 1
        return True

    def project(self, activity):
        for x, _ in activity.remaining():
            j = self._matching_block(x, activity.co, activity.used)
            if j is None:
                continue
            u, v = self.blocks[j].variables
            ss = self.s[j]
            if not ss:
                self.engine.fail("affine partition")
                return
            self.engine.tick(len(ss))
            weights = activity.co[u], activity.co[v]
            bounds = [s.bounds(*weights) for s in ss]
            activity.add(
                (u, v),
                partial(self._restrict_block, j, weights),
                min(lo for lo, _ in bounds),
                max(hi for _, hi in bounds),
            )

    def _visit_block(self, j):
        b = self.blocks[j]
        self.engine.visit(
            self.local,
            (
                b,
                tuple(self.s[j] or ()),
                self.holes,
                self.engine.domain_cap,
                self.engine.progressions,
            ),
            (*b.variables, *(i for i, _ in b.guards)),
            j,
        )

    def _round(self):
        e = self.engine
        if e.each(self._visit_block, range(len(self.blocks))):
            e._activity_rows(
                self._candidates,
                e,
                self.project,
                why="partition activity",
                extend=True,
                charge_sparse=True,
            )

    def prepare(self):
        e = self.engine
        if not self.prepared:
            for j, b in enumerate(self.blocks):
                e.tick()
                self.s[j] = self.enum(b)
                if self.s[j] is not None:
                    e.stats["blocks"] += 1
                    self.local(j)
                if e.conflict:
                    return
            self.prepared = True
        if self._row_epoch != e._row_epoch:
            self._candidates = self.candidates()
            self._row_epoch = e._row_epoch
        if self.neighbors is None:
            self.neighbors = defaultdict(dict)
            for j, b in enumerate(self.blocks):
                if self.s[j] is not None:
                    x, y = b.variables
                    self.neighbors[x].setdefault(y, j)
                    self.neighbors[y].setdefault(x, j)

    def run(self, work, rounds):
        e = self.engine
        previous, e.stats = e.stats, Counter()
        try:
            e.run_phase(self._round, work=work, rounds=rounds, prepare=self.prepare)
            return dict(e.stats, work=e.work, exhausted=int(e.exhausted))
        finally:
            e.stats = previous


@dataclass(frozen=True)
class AnalysisPolicy:
    work: int = 400_000
    rounds: int = 4
    partitions: bool = True
    cover: bool = True
    lattice: bool = True
    primes: tuple = ()  # extra cross-row finite-field closure is opt-in
    block_cap: int = 2048
    cooperation_rounds: int = 3  # maximum exchanges between inference strategies


def blocks_from_metadata(eos, index, *, work=50_000, cap=2048):
    """eos: trusted hard EO on signed Boolean semantic IDs (id,active value).
    cases: indexed singleton guarded rows. Exact integral affine
    definition for every case; unrelated guarded rows are retained by caller.
    No combinatorial subset search. Return a bounded subset of valid blocks.
    """
    budget = Budget(work)
    out = []
    seen = set()
    exhausted = False

    try:
        for eo in eos:
            budget.tick(len(eo) + 1)
            eo = tuple(eo)
            if not valid_partition(eo):
                continue
            guard_ids = {i for i, _ in eo}
            pairs = set()
            lists = [tuple(r for r in index.cases(g) if len(r.a) <= 2) for g in eo]
            for rs in lists:
                for r in rs:
                    budget.tick()
                    if r.eq and len(r.a) == 2:
                        i, j = (i for i, _ in r.a)
                        if i not in guard_ids and j not in guard_ids:
                            pairs.update(((i, j), (j, i)))
            fallback = {}
            for x, y in sorted(pairs):
                if len(out) >= cap:
                    raise Exhausted
                cases = []
                integral = True
                for rs in lists:
                    budget.tick(len(rs) + 1)
                    definition, terms = affine_case(rs, x, y)
                    if definition is None:
                        break
                    c, d, rhs = definition
                    integral &= not c % d and not rhs % d
                    cases.append((definition, terms))
                else:
                    b = Block((x, y), eo, tuple(cases))
                    # avoid both orientations of one block
                    key = (tuple(sorted((x, y))), eo)
                    if key not in seen:
                        if integral:
                            out.append(b)
                            seen.add(key)
                        else:
                            fallback.setdefault(key, b)
            for key, b in fallback.items():
                if key not in seen:
                    if len(out) >= cap:
                        raise Exhausted
                    out.append(b)
                    seen.add(key)
    except Exhausted:
        exhausted = True
    return tuple(out), dict(intake_work=budget.work, intake_exhausted=int(exhausted))


def infer(e, *, eos=(), guarded=(), policy=AnalysisPolicy()):
    """Run guarded relations on the caller's single private propagation state."""
    rows = tuple(e.rows.values())
    stats = Counter()
    left = policy.work
    e.progressions = progressions = policy.lattice or any(d.step > 1 for d in e.d)
    e.cover = cover = policy.cover and any(r.eq and len(r.a) >= 3 for r in rows)
    e.primes = policy.primes

    def finish():
        return Result(tuple(e.d), e.conflict, dict(stats, work=policy.work - left))

    if e.conflict:
        return finish()
    blocks = ()
    partition_work = (
        left // 8 if policy.partitions and eos and any(g.row.eq for g in guarded) else 0
    )
    graph_work = (
        min(8000, left // 4)
        if any(len(g.guards) == 1 and graph_candidate(g.row) for g in guarded)
        else 0
    )
    meter = Budget(max(partition_work, graph_work))
    cases = GuardedIndex.from_rows(guarded, meter)
    left -= meter.work
    stats.update(intake_work=meter.work, intake_exhausted=int(meter.exhausted))
    if partition_work and meter.work < partition_work:
        blocks, st = blocks_from_metadata(
            eos, cases, work=max(0, partition_work - meter.work), cap=policy.block_cap
        )
        left -= st["intake_work"]
        stats.update(
            intake_work=meter.work + st["intake_work"],
            intake_exhausted=int(meter.exhausted or st["intake_exhausted"]),
        )

    before_graph = e.version
    if cases.graph_guards:
        meter = Budget(max(0, min(graph_work, left // 4) - max(0, meter.work - partition_work)))
        conditional_graph(e, cases, meter)
        left -= meter.work
        stats["conditional_graph_work"] = meter.work
        if e.conflict:
            return finish()
    pending_feedback = e.version != before_graph or progressions or cover
    partition = Partitions(e, blocks) if blocks else None
    last = -1
    for round_index in range(max(1, policy.cooperation_rounds)):
        before = e.version
        if partition is not None and before != last and left >= 2:
            phase = partition.run(left // 2, policy.rounds)
            left -= phase["work"]
            stats.update({"partition_" + k: v for k, v in phase.items()})
            stats["partition_passes"] += 1
            if e.conflict:
                return finish()
            last = e.version
        if (pending_feedback or e.version != before) and left >= 2:
            pending_feedback = False
            if progressions:
                # Explicit supports may certify congruences without new bounds.
                for i, d in enumerate(e.d):
                    cost = 1 + len(d.vals or ())
                    if cost > left:
                        return finish()
                    left -= cost
                    q = d.progression()
                    if q != d:
                        e.set_domain(i, step=q.step, residue=q.residue, why="explicit support")
            e.saturate(
                work=left // 2 if round_index + 1 < policy.cooperation_rounds else left,
                rounds=min(e.rounds, policy.rounds),
            )
            left -= e.work
            stats["feedback_work"] += e.work
            stats["feedback_passes"] += 1
            stats["feedback_exhausted"] += int(e.exhausted)
            if e.conflict:
                return finish()
        stats["cooperation_rounds"] += 1
        if before == e.version or left < 2:
            break
    return finish()

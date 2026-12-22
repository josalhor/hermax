"""A bounded semantic-batch planner. No native SAT allocations or solver calls.

The database holds committed facts ONLY. Planning is pure. A caller must enforce
all retained rows and any selected domain units before calling commit().
"""

from dataclasses import dataclass
from collections import defaultdict, deque, Counter
from itertools import chain
from types import MappingProxyType
from collections.abc import Mapping
from .engine import Engine, Row, Domain, merge_row
from .queries import (
    interval_bounds,
    classify,
    project_equalities,
    prune_affine,
    prune_inequalities,
    subsume_globals,
)
from .guarded import GuardedIndex, GuardedRow, AnalysisPolicy, infer as infer_advanced
from .kernels import (
    Incidence,
    Budget,
    order_mask,
    record_order,
    difference_edges,
    order_window,
    topo_order,
    DifferenceGraph,
    dag_distances,
    Exhausted,
    Cardinality,
)
from .semantic import occurrence_activity


@dataclass(frozen=True, slots=True)
class Policy:
    work: int = 150_000
    graph_work: int = 150_000
    history_rows: int = 512
    max_terms: int = 50_000
    rounds: int = 4
    algebra: bool = False
    finite: bool = False
    projection: bool = False
    # Semantic graph deletion on binary/mixed variables is opt-in. Unlike direct
    # ladder implication paths, it is not guaranteed to preserve unit propagation.
    semantic_graph: bool = False
    clip_orders: bool = True
    prune_affine: bool = False  # optional, semantic redundancy (not general UP guarantee)
    prune_inequalities: bool = False  # retained-witness deletion, lazy batches only
    # Eager mode uses the same planner, but does not rescan large connected graphs.
    eager_history_rows: int = 16
    eager_work: int = 4000
    guarded_partitions: bool = False  # bounded guarded affine partition analysis


@dataclass(frozen=True, slots=True)
class Entry:
    row: Row
    # A direct two-primary-order-ladder relation, with no public aux side effects.
    order: bool = False
    # Only ordinary unconditional hard assertions can be premises.
    hard: bool = True
    # Set for guarded/reified/soft/opaque semantic entries. Always retain them.
    label: str = ""
    # A conditional hard assertion: guard -> row, never row by itself.
    guard: tuple | None = None
    global_rows: tuple = ()  # normalized consequences owned by a global payload

    def __post_init__(self):
        if self.guard is not None and (self.hard or self.order or self.guard[1] not in (0, 1)):
            raise ValueError("invalid guarded entry")


@dataclass(frozen=True, slots=True)
class Cost:
    clauses: int = 0
    literals: int = 0
    width: int = 0

    def __add__(self, other):
        return Cost(
            self.clauses + other.clauses,
            self.literals + other.literals,
            max(self.width, other.width),
        )

    def dominates(self, other):
        return (
            self.clauses <= other.clauses
            and self.literals <= other.literals
            and self.width <= other.width
        )


@dataclass(frozen=True, slots=True)
class Plan:
    scope: object
    epoch: int
    entries: tuple
    keep: tuple
    # Sound domains after this batch; metadata only, not automatically CNF units.
    narrowed: Mapping
    # Explicitly enforced contiguous subdomains, only for selected order endpoints.
    clipped: Mapping
    conflict: bool
    stats: dict
    # Capped exact projected rows, valid only once the entire batch is enforced.
    derived: tuple = ()
    relations: tuple = ()  # original relation conjunction, committed with the rows


def edge(row):
    """One-sided x-y<=c as y->x with cost c. Equality is not a single edge."""
    if (row.lo is None) != (row.hi is None):
        return next(difference_edges(row), None)


def ladder_cost(row, domains):
    u, v, w = edge(row)
    x, y = domains[v], domains[u]
    bad, lower, common, upper = order_window(x.lo, x.hi, y.lo, y.hi, w)
    if bad:
        return Cost(1, 0, 0)
    units = int(lower is not None) + int(upper is not None)
    # range length must not be restricted to Py_ssize_t for symbolic spans.
    binary = max(0, common.stop - common.start)
    return Cost(units + binary, units + 2 * binary, 2 if binary else int(bool(units)))


def unit_cost(declared, clipped):
    n = sum(int(d.lo > declared[i].lo) + int(d.hi < declared[i].hi) for i, d in clipped.items())
    return Cost(n, n, int(bool(n)))


def reduce_graph(entries, prior, *, allow_semantic=False, budget=150_000):
    """Append-only retained witnesses; no circular deletion and no domain assumptions.

    Prior rows are already enforced. For a DAG, consider nearer destinations first,
    reverse topological source order. Each path search is over retained edges only.
    No all-pairs closure: chain with one outgoing edge costs linear work. On budget
    exhaustion keep the rest. In cyclic graphs only direct parallel subsumption.
    """
    keep = [True] * len(entries)
    pairs = []
    previous = []
    vertices = set()
    work = 0

    def eligible(e):
        return e.hard and (e.order or allow_semantic) and edge(e.row) is not None

    for k, e in enumerate(entries):
        if eligible(e):
            u, v, w = edge(e.row)
            pairs.append((u, v, w, k))
            vertices.update((u, v))
    for e in prior:
        if eligible(e):
            u, v, w = edge(e.row)
            previous.append((u, v, w))
            vertices.update((u, v))
    if not pairs:
        return tuple(keep), 0, False
    top, _ = topo_order(previous + [p[:3] for p in pairs], vertices)
    rank = {} if top is None else {v: i for i, v in enumerate(top)}
    adj = defaultdict(dict)
    for u, v, w in previous:
        adj[u][v] = min(adj[u].get(v, w), w)
    # Cheapest parallel edge first. Acyclic processing makes all paths available
    # from nearer successors without materializing dense transitive closure.
    if top is not None:
        pairs.sort(key=lambda t: (-rank[t[0]], rank[t[1]], t[2], t[3]))
    else:
        pairs.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    exhausted = False

    def implies(u, v, w):
        nonlocal work, exhausted
        if v in adj[u] and adj[u][v] <= w:
            return True
        if top is None or not adj[u]:
            return False

        def tick():
            nonlocal work
            work += 1
            if work > budget:
                raise Exhausted

        try:
            d = dag_distances(lambda a: adj[a].items(), {u: 0}, (u,), tick, rank=rank, target=v)
            return v in d and d[v] <= w
        except Exhausted:
            exhausted = True
            return False

    for u, v, w, k in pairs:
        if not exhausted and implies(u, v, w):
            keep[k] = False
        else:
            adj[u][v] = min(adj[u].get(v, w), w)
    return tuple(keep), work, exhausted


def legacy_selection(entries, prior=()):
    """Native two-hop cost baseline, expressed in the same offset coordinates."""

    def native(e):
        if e.hard and e.order and (ed := edge(e.row)) is not None:
            u, v, w = ed
            return v, u, -w

    orders = {}
    for e in prior:
        if (ed := native(e)) is not None:
            record_order(orders, *ed)
    return order_mask(orders, map(native, entries))


class Facts:
    """Private extension of ModelFacts. No inference can publish pending knowledge.
    IDs are dense semantic atom IDs; never DIMACS IDs. All scopes are model-local.
    Historical source rows are immutable, indexed; no global rescan on posting.
    """

    def __init__(self):
        self.declared = []
        self.domains = []
        self._rows, self._relations = Incidence(), Incidence()
        self._has_counted_relations = False
        self.rows, self.incidence = self._rows.items, self._rows.by_atom
        self.relations, self._relation_incidence = self._relations.items, self._relations.by_atom
        self.internal = set()
        self._scope = object()
        self.epoch = 0
        self.inconsistent = False
        self.ranges = {}
        self.guarded = GuardedIndex()

    def atom(self, d):
        if d.lo > d.hi:
            raise ValueError("invalid domain")
        i = len(self.declared)
        self.declared.append(d)
        self.domains.append(d)
        self.epoch += 1
        return i

    def _record(self, e):
        if e.guard is not None:
            self.guarded.record(e.guard, e.row)
            return
        if not e.hard:
            return
        # Identical committed entries have the same enforcement semantics.
        # Keep distinct labels/order classifications: other passes use them.
        if self._rows.add(e, (i for i, _ in e.row.a)):
            r = e.row
            merged = merge_row(self.ranges.get(r.a), r)
            self.ranges[r.a] = merged
            if merged.impossible:
                self.inconsistent = True

    def record_committed(self, row, *, order=False):
        # External caller must have enforced this row or proved it from enforced facts.
        self._record(Entry(row, order))
        self.epoch += 1

    def record_domain(self, i, nd):
        """Publish an independently enforced restriction of the current domain."""
        if nd is not None:
            nd = self.domains[i].intersect(nd.lo, nd.hi, nd.vals, step=nd.step, residue=nd.residue)
        if nd is None:
            self.inconsistent = True
            self.epoch += 1
        elif nd != self.domains[i]:
            self.domains[i] = nd
            self.epoch += 1

    def record_bound(self, i, lo=None, hi=None):
        self.record_domain(i, self.domains[i].intersect(lo, hi))

    def record_relation(self, members, pairs):
        if self._relations.add((members, pairs), members):
            self._has_counted_relations |= isinstance(pairs, Cardinality) and pairs.counted
            self.epoch += 1

    def record_table(self, x, y, pairs):
        self.record_relation((x, y), tuple(pairs))

    def record_distinct(self, variables):
        self.record_relation(tuple(variables), None)

    def record_internal(self, i):
        self.internal.add(i)
        self.epoch += 1

    def _connected(self, seeds, row_limit, term_limit, relation_limit=0, pending=()):
        """Select whole facts through one bounded incidence traversal.

        Preserve arithmetic-first priority and the three relation-hop cap.
        Every newly reached column can expose both kinds of fact. Independent
        quotas allow either family to finish even if the other is exhausted.
        No temporary premise is installed in the committed index.
        """
        atoms = set(seeds)
        rows, relations = [], []
        row_seen, rel_seen = set(), set()
        row_work, terms, rel_work = 0, 0, 0
        pending_index = defaultdict(list)
        base = len(self.relations)
        for k, (members, spec) in enumerate(pending, base):
            cost = len(members) + 1 + (0 if spec is None else len(spec))
            if rel_work + cost > relation_limit // 2:
                break
            rel_work += cost
            Incidence.index(pending_index, members, k)

        def close_rows(frontier):
            nonlocal row_work, terms, row_limit
            q = deque(sorted(frontier))
            added = set()
            while q and len(rows) < row_limit and row_work < term_limit:
                for k in reversed(self.incidence.get(q.popleft(), ())):
                    if row_work >= term_limit or len(rows) >= row_limit:
                        return added
                    row_work += 1
                    if k in row_seen:
                        continue
                    row_seen.add(k)
                    e = self.rows[k]
                    terms += 1 + len(e.row.a)
                    if terms > term_limit:
                        row_limit = len(rows)
                        return added
                    rows.append(e)
                    for i, _ in e.row.a:
                        if i not in atoms:
                            atoms.add(i)
                            added.add(i)
                            q.append(i)
            return added

        def follow_relations(frontier):
            nonlocal rel_work
            new = set()
            for i in sorted(frontier):
                for k in chain(self._relation_incidence.get(i, ()), pending_index.get(i, ())):
                    if rel_work >= relation_limit:
                        return new
                    rel_work += 1
                    if k in rel_seen:
                        continue
                    rel_seen.add(k)
                    members, spec = self.relations[k] if k < base else pending[k - base]
                    cost = len(members) + (0 if spec is None else len(spec))
                    if rel_work + cost > relation_limit:
                        # Preserve the old bounded-prefix selection.
                        return new
                    rel_work += cost
                    relations.append((members, spec))
                    new.update(i for i in members if i not in atoms)
                    atoms.update(members)
            return new

        close_rows(atoms)
        frontier = atoms.copy()
        for _ in range(3):
            if not frontier or rel_work >= relation_limit:
                break
            new = follow_relations(frontier)
            if not new:
                break
            frontier = new | close_rows(new)
        return rows, relations, atoms, row_work, rel_work

    def _committed_occurrences(self, entries, pending, owners, meter):
        """Find relevant committed GCCs by exact predicate owner, not a history scan."""

        seen = set(pending)
        visited = set()
        visited_relations = set()
        for e in entries:
            if not meter.charge(1 + len(e.row.a)):
                return
            if not e.hard or not e.row.eq:
                continue
            for i, _ in e.row.a:
                for owner in owners.get(i, ()):
                    if not meter.charge(1):
                        return
                    if owner in visited:
                        continue
                    visited.add(owner)
                    for k in self._relation_incidence.get(owner, ()):
                        if not meter.charge(1):
                            return
                        # Charge each incidence as before, but hash the full
                        # relation only on the first visit to its stable ID.
                        if k in visited_relations:
                            continue
                        visited_relations.add(k)
                        relation = self.relations[k]
                        if (
                            isinstance(relation[1], Cardinality)
                            and relation[1].counted
                            and relation not in seen
                        ):
                            seen.add(relation)
                            yield relation

    def plan(
        self,
        entries,
        policy=Policy(),
        *,
        eager=False,
        baseline_mask=None,
        exact_one_groups=(),
        guarded_rows=(),
        pending_relations=(),
        global_candidates=(),
        families=None,
        family_owners=None,
    ):
        es = tuple(entries)
        global_candidates = tuple(global_candidates)
        pending_relations = tuple(
            dict.fromkeys(
                chain(pending_relations, (r for _, _, _, rs in global_candidates for r in rs))
            )
        )

        def finish(keep, narrowed, clipped, conflict, stats, derived=()):
            return Plan(
                self._scope,
                self.epoch,
                es,
                keep,
                MappingProxyType(narrowed),
                MappingProxyType(clipped),
                conflict,
                stats,
                derived,
                pending_relations,
            )

        stats = Counter()
        keep = tuple(True for _ in es)
        # Unsupported or scoped rows cannot be learned. They are always retained.
        hard = [e for e in es if e.hard]
        if self.inconsistent:
            return finish(keep, {}, {}, True, {"prior_conflict": 1})
        work = policy.eager_work if eager else policy.work
        has_guarded = bool(policy.guarded_partitions and guarded_rows)
        terms = sum(len(e.row.a) + 1 for e in hard)
        if has_guarded:
            terms += sum(len(g.row.a) + len(g.guards) + 1 for g in guarded_rows)
            terms += sum(len(group) for group in exact_one_groups)
        if terms > policy.max_terms:
            # A large connected batch can still contain locally redundant rows.
            # Only committed bounds and declared-domain activity are premises.
            meter = Budget(work // 4)
            if policy.prune_inequalities and not eager:
                mask = list(keep)
                for k, e in enumerate(es):
                    if not meter.charge(1 + len(e.row.a)):
                        break
                    if e.hard and not (e.order or e.label):
                        r = e.row
                        answer = classify(
                            r, *interval_bounds(r.a, self.declared, self.ranges.get(r.a))
                        )
                        if answer == "TRUE":
                            mask[k] = False
                        elif answer in ("FALSE", "INCONSISTENT"):
                            return finish(
                                keep,
                                {},
                                {},
                                True,
                                dict(skipped_large=1, inequality_work=meter.work),
                            )
                keep = tuple(mask)
            return finish(
                keep,
                {},
                {},
                False,
                dict(skipped_large=1, removed=len(es) - sum(keep), inequality_work=meter.work),
            )
        removed = set()
        if global_candidates and not eager and work:
            cp, arithmetic, used = subsume_globals(
                global_candidates,
                self._relations,
                min(work // 8, 20000),
                prior_ranges=self.ranges,
                entries=es,
            )
            removed.update(cp)
            removed.update(arithmetic)
            keep = tuple(k not in removed for k in range(len(es)))
            stats.update(
                global_subsumed=len(cp), global_affine_removed=len(arithmetic), structural_work=used
            )
        atoms = {i for e in hard for i, _ in e.row.a}
        if has_guarded:
            atoms.update(i for g in guarded_rows for i, _ in g.row.a)
            atoms.update(i for g in guarded_rows for i, _ in g.guards)
            atoms.update(i for group in exact_one_groups for i, _ in group)
        # Standalone globals retain their native filtering. Connected
        # relations, however, can benefit from joint inference even
        # in models without any explicitly posted arithmetic.
        if not atoms and policy.finite and pending_relations:
            seen = set()
            budget = Budget(min(policy.max_terms, work // 8))
            for members, tuples in pending_relations:
                if not budget.charge(len(members) + 1):
                    break
                atoms.update(
                    i
                    for i in members
                    if i in seen or i in self._relation_incidence or i in self.incidence
                )
                seen.update(members)
            stats["relation_seed_work"] = budget.work
        if not atoms and not hard and not has_guarded:
            return finish(keep, {}, {}, False, dict(stats, skipped_large=0))
        hist, relations, atoms, hwork, relwork = self._connected(
            atoms,
            policy.eager_history_rows if eager else policy.history_rows,
            min(policy.max_terms - terms, policy.eager_work if eager else policy.max_terms),
            min(policy.max_terms, work // 4) if policy.finite else 0,
            pending_relations if policy.finite else (),
        )
        stats.update(history_rows=len(hist), history_work=hwork)
        if policy.finite and work:
            stats["relation_work"] = relwork
        ids = sorted(atoms)
        ren = {v: i for i, v in enumerate(ids)}
        if len(ids) > policy.max_terms:
            return finish(keep, {}, {}, False, {"skipped_large": 1})

        ds = [self.domains[i] for i in ids]
        rows = [e.row.remap(ren) for e in hist + hard]
        graph = [ed for r in rows if (ed := edge(r)) is not None]
        # DAG closure avoids slow repeated tightening. General cyclic closure is bounded.
        meter = Budget(work)
        gd, bad = DifferenceGraph(ds, graph, meter).bounds(dag_only=True)
        gw = stats["dag_work"] = meter.work
        if bad:
            return finish(keep, {}, {}, True, dict(stats))
        if gd is not None:
            ds = gd
        en = Engine(
            ds,
            rounds=policy.rounds,
            work=max(0, work - gw),
            graph=gd is None and bool(graph),
            algebra=policy.algebra,
            finite=policy.finite,
            congruence=True,
        )
        for r in rows:
            en.learn(r)
        for members, tuples in relations:
            en.add_relation((ren[i] for i in members), tuples)
        derived = []
        if policy.projection and work:
            p, ps = project_equalities(
                rows, (ren[i] for i in ids if i in self.internal), work_limit=work // 2
            )
            for r, _ in p:
                en.learn(r)
                derived.append(r.remap(ids))
            if p:
                # Analyze only projected rows on their compact semantic support.
                pi = sorted({i for r, _ in p for i, _ in r.a})
                pm = {i: j for j, i in enumerate(pi)}
                pe = Engine(
                    [en.d[i] for i in pi],
                    rounds=policy.rounds,
                    work=work // 4,
                    graph=False,
                    algebra=True,
                    finite=policy.finite,
                    congruence=True,
                    eq_support=128,
                )
                for r, _ in p:
                    pe.learn(r.remap(pm))
                pe.saturate()
                stats["projection_inference_work"] = pe.work
                if pe.conflict:
                    return finish(keep, {}, {}, True, dict(stats))
                for i, d in zip(pi, pe.d):
                    en.set_domain(i, d.lo, d.hi, d.vals, why="projected equality")
            stats["projection_rows"] = len(p)
            stats["projection_work"] = ps["work"]
        en.saturate()
        stats["inference_work"] = en.work
        stats["budget_exhausted"] = int(en.exhausted)
        if en.conflict:
            return finish(keep, {}, {}, True, dict(stats))
        narrowed = {i: d for i, d in zip(ids, en.d) if d != self.domains[i]}
        if has_guarded and work:
            # All selected guard and row IDs are in the compact batch support.
            # Do not copy every integer in the model for a small eager posting.
            eos = tuple(tuple((ren[i], v) for i, v in group) for group in exact_one_groups)
            guarded = tuple(
                GuardedRow(tuple((ren[i], v) for i, v in g.guards), g.row.remap(ren))
                for g in guarded_rows
            )
            # Reuse the ordinary engine and its selected exact relations.
            # Advanced deductions are private until the complete analysis
            # succeeds; the hard-only narrowed snapshot above is our fallback.
            analysis_rows = tuple(en.rows.values())
            lattice = not eager and (
                any(r.eq and any(abs(a) > 1 for _, a in r.a) for r in analysis_rows)
                or any(g.row.eq and any(abs(a) > 1 for _, a in g.row.a) for g in guarded)
                or any(d.vals is not None and len(d.vals) > 1 for d in en.d)
            )
            analysis = infer_advanced(
                en,
                eos=eos,
                guarded=guarded,
                policy=AnalysisPolicy(
                    work=min(work // 2, 100_000), partitions=True, cover=False, lattice=lattice
                ),
            )
            stats.update({"analysis_" + k: v for k, v in analysis.stats.items()})
            stats["analysis_conflict"] = int(analysis.conflict)
            # Guarded contradictions remain advisory until native provenance
            # is independently validated. Hard-row conflicts above are authoritative.
            if not analysis.conflict:
                for i, exact in zip(ids, analysis.domains):
                    d = exact.small_domain(en.domain_cap)
                    if d != self.domains[i]:
                        narrowed[i] = d
        if families and not eager and policy.finite:
            # Preserve the original pending-batch allowance. Optional history
            # discovery must never starve this pass of its own work budget.
            if pending_relations:
                meter = Budget(min(work // 8, 100000))
                ok = occurrence_activity(
                    es, pending_relations, families, self.declared, self.domains, narrowed, meter
                )
                stats["occurrence_activity_work"] = meter.work
                if not ok:
                    return finish(keep, {}, {}, True, dict(stats))
            if family_owners and self._has_counted_relations:
                lookup = Budget(min(work // 32, 5000))
                historical = tuple(
                    self._committed_occurrences(es, pending_relations, family_owners, lookup)
                )
                stats["occurrence_lookup_work"] = lookup.work
                if historical:
                    meter = Budget(min(work // 16, 30000))
                    ok = occurrence_activity(
                        es, historical, families, self.declared, self.domains, narrowed, meter
                    )
                    stats["occurrence_history_work"] = meter.work
                    if not ok:
                        return finish(keep, {}, {}, True, dict(stats))
        stats["values_removed"] = sum(self.domains[i].size - d.size for i, d in narrowed.items())
        # Baseline direct + two-hop order pruning is already in Hermax. We report
        # a legacy cost-control for the order fragment, not just naive all-row cost.
        keep, gwork, gex = reduce_graph(
            es, hist, allow_semantic=policy.semantic_graph, budget=min(policy.graph_work, work)
        )
        stats["graph_work"] = gwork
        stats["graph_exhausted"] = int(gex)

        # Cost clipping only for actual direct-order rows; do not lower or rewrite
        # generic rows. Units are mandatory when narrowed bounds are used in emission.
        def is_order(e):
            return e.hard and e.order and edge(e.row) is not None

        def costs(mask, domains):
            c = Cost()
            for take, e in zip(mask, es):
                if take and is_order(e):
                    c += ladder_cost(e.row, domains)
            return c

        legacy = legacy_selection(es, hist) if baseline_mask is None else tuple(baseline_mask)
        if len(legacy) != len(es):
            raise ValueError("bad baseline mask")
        # History order above is incidence selection, not the native insertion
        # order: exact native validation must compare actual baseline counts.
        # For pure current batches (no history), this is exactly the legacy cost.
        before = costs(tuple(True for _ in es), self.declared)
        legacy_cost = costs(legacy, self.declared)
        reduced = costs(keep, self.declared)
        if not reduced.dominates(legacy_cost):
            # Keep the safe legacy witness set if bounded graph search missed a path.
            keep = legacy
            reduced = legacy_cost
        if policy.prune_affine and work:
            keep, info = prune_affine(es, keep, hist, budget=min(work // 4, policy.graph_work))
            stats.update(info)
        if policy.prune_inequalities and not eager and work:
            keep, info = prune_inequalities(
                es,
                keep,
                hist,
                self.declared,
                budget=min(work // 4, policy.graph_work, 20000),
            )
            stats.update(info)
        if removed:
            keep = tuple(take and k not in removed for k, take in enumerate(keep))
            reduced = costs(keep, self.declared)
        if policy.prune_inequalities and not eager and work:
            keep = tuple(
                take
                and not (e.hard and not (e.order or e.label) and not e.row.a and e.row.holds(()))
                for take, e in zip(keep, es)
            )
        clipped = {}
        if policy.clip_orders:
            affected = {i for take, e in zip(keep, es) if take and is_order(e) for i, _ in e.row.a}
            trial = {
                i: Domain(narrowed.get(i, self.domains[i]).lo, narrowed.get(i, self.domains[i]).hi)
                for i in affected
            }
            trial = {
                i: d
                for i, d in trial.items()
                if d.lo != self.declared[i].lo or d.hi != self.declared[i].hi
            }

            class Overlay:
                def __getitem__(_, i):
                    return trial.get(i, self.declared[i])

            candidate = costs(keep, Overlay()) + unit_cost(self.declared, trial)
            if candidate.dominates(reduced) and candidate != reduced:
                clipped = trial
                reduced = candidate
        stats.update(
            {
                "removed": len(es) - sum(keep),
                "order_raw_clauses": before.clauses,
                "order_legacy_clauses": legacy_cost.clauses,
                "order_final_clauses": reduced.clauses,
                "order_final_literals": reduced.literals,
                "clipped_atoms": len(clipped),
            }
        )
        return finish(keep, narrowed, clipped, False, dict(stats), tuple(derived))

    def commit(self, plan):
        if plan.scope is not self._scope or plan.epoch != self.epoch:
            raise RuntimeError("stale or already committed plan")
        # Must only be called after backend enforcement is successful. Record the
        # ORIGINAL semantic conjunction; deletion certificates establish it.
        self.inconsistent |= plan.conflict
        if not plan.conflict:
            for e in plan.entries:
                self._record(e)
            for r in plan.derived:
                # Avoid registering identical arithmetic facts again.
                if self.ranges.get(r.a) != r:
                    self._record(Entry(r, label="projected_equality"))
            for i, d in plan.narrowed.items():
                self.record_domain(i, d)
            for members, spec in plan.relations:
                self.record_relation(members, spec)
        self.epoch += 1

    def ask(self, row):
        """Cheap committed-only interval query. UNKNOWN is deliberately common."""
        if self.inconsistent:
            return "INCONSISTENT"
        return classify(row, *interval_bounds(row.a, self.domains, self.ranges.get(row.a)))

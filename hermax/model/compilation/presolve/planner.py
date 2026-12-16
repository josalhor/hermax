"""A bounded semantic-batch planner. No native SAT allocations or solver calls.

The database holds committed facts ONLY. Planning is pure. A caller must enforce
all retained rows and any selected domain units before calling commit().
"""

from dataclasses import dataclass
from collections import defaultdict, deque, Counter
from heapq import heappush, heappop
from itertools import islice, chain
from .engine import Engine, Row, Domain, merge_row
from .projection import project_equalities
from .queries import interval_bounds, classify
from .guarded import GuardedIndex, GuardedRow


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
    epoch: int
    entries: tuple
    keep: tuple
    # Sound domains after this batch; metadata only, not automatically CNF units.
    narrowed: dict
    # Explicitly enforced contiguous subdomains, only for selected order endpoints.
    clipped: dict
    conflict: bool
    stats: dict
    # Capped exact projected rows, valid only once the entire batch is enforced.
    derived: tuple = ()


def edge(row):
    """One-sided x-y<=c as y->x with cost c. Equality is not a single edge."""
    if len(row.a) != 2 or tuple(a for _, a in row.a) != (1, -1):
        return None
    (x, _), (y, _) = row.a
    if row.lo is None and row.hi is not None:
        return y, x, row.hi
    if row.hi is None and row.lo is not None:
        return x, y, -row.lo
    return None


def ladder_cost(row, domains):
    u, v, w = edge(row)  # v <= u + w
    x, y = domains[v], domains[u]
    if x.hi <= y.lo + w:
        return Cost()
    if x.lo > y.hi + w:
        return Cost(1, 0, 0)
    units = int(x.lo > y.lo + w) + int(x.hi > y.hi + w)
    binary = max(0, min(x.hi, y.hi + w) - max(x.lo, y.lo + w))
    return Cost(units + binary, units + 2 * binary, 2 if binary else int(bool(units)))


def unit_cost(declared, clipped):
    n = sum(int(d.lo > declared[i].lo) + int(d.hi < declared[i].hi) for i, d in clipped.items())
    return Cost(n, n, int(bool(n)))


def topo_order(edges, vertices):
    out = defaultdict(list)
    deg = {i: 0 for i in vertices}
    for u, v, w in edges:
        out[u].append((v, w))
        deg[v] += 1
    q = deque(sorted(i for i, d in deg.items() if not d))
    top = []
    while q:
        u = q.popleft()
        top.append(u)
        for v, _ in out[u]:
            deg[v] -= 1
            if not deg[v]:
                q.append(v)
    return (top, out) if len(top) == len(deg) else (None, out)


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
        d = {u: 0}
        heap = [(rank[u], u)]
        while heap:
            _, a = heappop(heap)
            if a == v:
                return d[a] <= w
            for b, c in adj[a].items():
                work += 1
                if work > budget:
                    exhausted = True
                    return False
                if rank[b] > rank[v]:
                    continue
                val = d[a] + c
                if b not in d:
                    heappush(heap, (rank[b], b))
                    d[b] = val
                elif val < d[b]:
                    d[b] = val
        return False

    for u, v, w, k in pairs:
        if not exhausted and implies(u, v, w):
            keep[k] = False
        else:
            adj[u][v] = min(adj[u].get(v, w), w)
    return tuple(keep), work, exhausted


def legacy_selection(entries, prior=()):
    """Reference of ModelFacts' direct + first-eight two-hop order inference.
    Used ONLY as a cost-control for the order subset, never for unsupported rows.
    """
    adj = defaultdict(dict)
    keep = []

    # Native stores x+offset<=y, the reverse of our cost edge.
    def insert(e):
        y, x, c = edge(e.row)
        adj[x][y] = min(adj[x].get(y, c), c)

    for e in prior:
        if e.hard and e.order and edge(e.row) is not None:
            insert(e)
    for e in entries:
        if not (e.hard and e.order and edge(e.row) is not None):
            keep.append(True)
            continue
        y, x, c = edge(e.row)
        a = adj[x]
        known = (y in a and a[y] <= c) or any(
            y in adj[m] and w + adj[m][y] <= c for m, w in islice(a.items(), 8)
        )
        keep.append(not known)
        if not known:
            insert(e)
    return tuple(keep)


def dag_tighten(domains, edges, budget):
    """Exact extrema for a DAG of differences on contiguous intervals.
    Sparse domains use sound interval outer bounds here; Engine handles holes.
    """
    if not edges:
        return None, False, 0
    if len(domains) + 3 * len(edges) > budget:
        return None, False, 0
    top, out = topo_order(edges, range(len(domains)))
    if top is None:
        return None, False, 0
    lo = [d.lo for d in domains]
    hi = [d.hi for d in domains]
    for u in top:
        for v, w in out[u]:
            hi[v] = min(hi[v], hi[u] + w)
    for u in reversed(top):
        for v, w in out[u]:
            lo[u] = max(lo[u], lo[v] - w)
    work = len(domains) + 3 * len(edges)
    if any(a > b for a, b in zip(lo, hi)):
        return None, True, work
    result = []
    for d, a, b in zip(domains, lo, hi):
        narrowed = d.intersect(a, b)
        if narrowed is None:
            return None, True, work
        result.append(narrowed)
    return result, False, work


class Facts:
    """Private extension of ModelFacts. No inference can publish pending knowledge.
    IDs are dense semantic atom IDs; never DIMACS IDs. All scopes are model-local.
    Historical source rows are immutable, indexed; no global rescan on posting.
    """

    def __init__(self):
        self.declared = []
        self.domains = []
        self.rows = []
        self._row_keys = set()
        self.incidence = defaultdict(list)
        self.tables = []
        self.distinct = []
        self._relation_incidence = defaultdict(list)
        self.internal = set()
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
        if e in self._row_keys:
            return
        self._row_keys.add(e)
        k = len(self.rows)
        self.rows.append(e)
        r = e.row
        merged = merge_row(self.ranges.get(r.a), r)
        self.ranges[r.a] = merged
        if merged.lo is not None and merged.hi is not None and merged.lo > merged.hi:
            self.inconsistent = True
        for i, _ in e.row.a:
            self.incidence[i].append(k)

    def record_committed(self, row, *, order=False):
        # External caller must have enforced this row or proved it from enforced facts.
        self._record(Entry(row, order))
        self.epoch += 1

    def record_bound(self, i, lo=None, hi=None):
        """Record an independently enforced unconditional bound, never a guess."""
        d = self.domains[i]
        nd = d.intersect(lo, hi)
        if nd is None:
            self.inconsistent = True
            self.epoch += 1
        elif nd is not d:
            self.domains[i] = nd
            self.epoch += 1

    def record_table(self, x, y, pairs):
        k = len(self.tables)
        self.tables.append((x, y, tuple(pairs)))
        for i in dict.fromkeys((x, y)):
            self._relation_incidence[i].append((0, k))
        self.epoch += 1

    def record_distinct(self, variables):
        v = tuple(variables)
        k = len(self.distinct)
        self.distinct.append(v)
        for i in dict.fromkeys(v):
            self._relation_incidence[i].append((1, k))
        self.epoch += 1

    def _select_relations(self, atoms, limit, pending_distinct=()):
        """Bounded incident-only selection of trusted relations.

        An entire relation is selected or omitted. Three frontier layers
        preserve a small locality radius without scanning unrelated history.
        """
        tables, distinct = [], []
        seen = set()
        frontier = sorted(atoms)
        work = 0
        # Pending relations participate in the same bounded incidence walk.
        # They are not installed into the committed database during planning.
        pending_index = defaultdict(list)
        base = len(self.distinct)
        for k, members in enumerate(pending_distinct, base):
            if work + len(members) + 1 > limit // 2:
                break
            work += len(members) + 1
            for i in dict.fromkeys(members):
                pending_index[i].append((1, k))
        for _ in range(3):
            next_atoms = set()
            for i in frontier:
                for key in chain(self._relation_incidence.get(i, ()), pending_index.get(i, ())):
                    if work >= limit:
                        return tables, distinct, work
                    work += 1
                    if key in seen:
                        continue
                    seen.add(key)
                    kind, k = key
                    if kind == 0:
                        x, y, pairs = self.tables[k]
                        members = (x, y)
                        cost = len(pairs) + 2
                    else:
                        members = self.distinct[k] if k < base else pending_distinct[k-base]
                        cost = len(members)
                    if work + cost > limit:
                        return tables, distinct, work
                    work += cost
                    if kind == 0:
                        tables.append(self.tables[k])
                    else:
                        distinct.append(members)
                    for j in members:
                        if j not in atoms:
                            next_atoms.add(j)
                            atoms.add(j)
            if not next_atoms:
                break
            frontier = sorted(next_atoms)
        return tables, distinct, work

    def record_internal(self, i):
        self.internal.add(i)
        self.epoch += 1

    def _history(self, atoms, limit, term_limit):
        # Bounded deterministic incidence walk, never materialize an entire large list.
        q = deque(sorted(atoms))
        visited = set(atoms)
        seen = set()
        out = []
        work = 0
        terms = 0
        cap = max(1, term_limit)
        while q and len(out) < limit and work < cap:
            i = q.popleft()
            for k in reversed(self.incidence.get(i, ())):
                work += 1
                if work >= cap or len(out) >= limit:
                    break
                if k in seen:
                    continue
                seen.add(k)
                e = self.rows[k]
                terms += len(e.row.a) + 1
                if terms > term_limit:
                    return out, visited, work
                out.append(e)
                for j, _ in e.row.a:
                    if j not in visited:
                        visited.add(j)
                        q.append(j)
        return out, visited, work

    def plan(
        self, entries, policy=Policy(), *, eager=False, baseline_mask=None, exact_one_groups=(), guarded_rows=(), pending_distinct=()
    ):
        es = tuple(entries)
        stats = Counter()
        keep = tuple(True for _ in es)
        # Unsupported or scoped rows cannot be learned. They are always retained.
        hard = [e for e in es if e.hard]
        if self.inconsistent:
            return Plan(self.epoch, es, keep, {}, {}, True, {"prior_conflict": 1})
        work = policy.eager_work if eager else policy.work
        has_guarded = bool(policy.guarded_partitions and exact_one_groups and guarded_rows)
        terms = sum(len(e.row.a) + 1 for e in hard)
        if has_guarded:
            terms += sum(len(g.row.a) + len(g.guards) + 1 for g in guarded_rows)
            terms += sum(len(group) for group in exact_one_groups)
        if (not hard and not has_guarded) or terms > policy.max_terms:
            return Plan(self.epoch, es, keep, {}, {}, False, {"skipped_large": int(terms > policy.max_terms)})
        atoms = {i for e in hard for i, _ in e.row.a}
        if has_guarded:
            atoms.update(i for g in guarded_rows for i, _ in g.row.a)
            atoms.update(i for g in guarded_rows for i, _ in g.guards)
            atoms.update(i for group in exact_one_groups for i, _ in group)
        hist, atoms, hwork = self._history(
            atoms,
            policy.eager_history_rows if eager else policy.history_rows,
            min(policy.max_terms - terms, policy.eager_work if eager else policy.max_terms),
        )
        stats["history_rows"] = len(hist)
        stats["history_work"] = hwork
        # Optional definition graph: only explicit registered relations.
        # Eager uses the same passes, with a much smaller budget.
        # No guessing of nonlinear definitions from SAT clauses.
        tables = []
        distinct = []
        if policy.finite and work:
            tables, distinct, relwork = self._select_relations(
                atoms, min(policy.max_terms, work // 4), pending_distinct,
            )
            stats["relation_work"] = relwork
        ids = sorted(atoms)
        ren = {v: i for i, v in enumerate(ids)}
        if len(ids) > policy.max_terms:
            return Plan(self.epoch, es, keep, {}, {}, False, {"skipped_large": 1})

        def local(r):
            return Row.make([(ren[i], a) for i, a in r.a], r.lo, r.hi)

        ds = [self.domains[i] for i in ids]
        rows = [local(e.row) for e in hist + hard]
        graph = [ed for r in rows if (ed := edge(r)) is not None]
        # DAG closure avoids slow repeated tightening. General cyclic closure is bounded.
        gd, bad, gw = dag_tighten(ds, graph, work)
        stats["dag_work"] = gw
        if bad:
            return Plan(self.epoch, es, keep, {}, {}, True, dict(stats))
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
        for x, y, p in tables:
            en.add_table(ren[x], ren[y], p)
        for v in distinct:
            en.add_distinct(ren[i] for i in v)
        derived = []
        if policy.projection and work:
            p, ps = project_equalities(
                rows, (ren[i] for i in self.internal if i in ren), work_limit=work // 2
            )
            for r, _ in p:
                en.learn(r)
                derived.append(Row.make([(ids[i], a) for i, a in r.a], r.lo, r.hi))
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
                    pe.learn(Row.make([(pm[i], a) for i, a in r.a], r.lo, r.hi))
                pe.saturate()
                stats["projection_inference_work"] = pe.work
                if pe.conflict:
                    return Plan(self.epoch, es, keep, {}, {}, True, dict(stats))
                for i, d in zip(pi, pe.d):
                    en.set_domain(i, d.lo, d.hi, d.vals, why="projected equality")
            stats["projection_rows"] = len(p)
            stats["projection_work"] = ps["work"]
        en.saturate()
        stats["inference_work"] = en.work
        stats["budget_exhausted"] = int(en.exhausted)
        if en.conflict:
            return Plan(self.epoch, es, keep, {}, {}, True, dict(stats))
        narrowed = {i: d for i, d in zip(ids, en.d) if d != self.domains[i]}
        if has_guarded and work:
            from .analysis import AnalysisPolicy, infer as infer_advanced

            # All selected guard and row IDs are in the compact batch support.
            # Do not copy every integer in the model for a small eager posting.
            eos = tuple(tuple((ren[i], v) for i, v in group) for group in exact_one_groups)
            guarded = tuple(
                GuardedRow(tuple((ren[i], v) for i, v in g.guards), local(g.row))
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
                en.d,
                analysis_rows,
                eos=eos,
                guarded=guarded,
                policy=AnalysisPolicy(
                    work=min(work // 2, 100_000), partitions=True, cover=False, lattice=lattice
                ),
                engine=en,
            )
            stats.update({"analysis_" + k: v for k, v in analysis.stats.items()})
            stats["analysis_conflict"] = int(analysis.conflict)
            # Guarded contradictions remain advisory until native provenance
            # is independently validated. Hard-row conflicts above are authoritative.
            if not analysis.conflict:
                for i, d in zip(ids, analysis.domains):
                    if d != self.domains[i]:
                        narrowed[i] = d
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
            from .redundancy import prune

            keep, info = prune(es, keep, hist, budget=min(work // 4, policy.graph_work))
            stats.update(info)
        if policy.prune_inequalities and not eager and work:
            from .inequalities import prune_inequalities

            keep, info = prune_inequalities(
                es, keep, hist, self.declared,
                budget=min(work // 4, policy.graph_work, 20000),
            )
            stats.update(info)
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
        return Plan(self.epoch, es, keep, narrowed, clipped, False, dict(stats), tuple(derived))

    def commit(self, plan):
        if plan.epoch != self.epoch:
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
                self.domains[i] = d
        self.epoch += 1

    def ask(self, row):
        """Cheap committed-only interval query. UNKNOWN is deliberately common."""
        if self.inconsistent:
            return "INCONSISTENT"
        return classify(row, *interval_bounds(row.a, self.domains, self.ranges.get(row.a)))

"""A bounded semantic-batch planner. No native SAT allocations or solver calls.

The database holds committed facts ONLY. Planning is pure. A caller must enforce
all retained rows and any selected domain units before calling commit().
"""

from dataclasses import dataclass
from collections import defaultdict, deque, Counter
from heapq import heappush, heappop
from itertools import islice
from .engine import Engine, Row, Domain
from .projection import project_equalities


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
    extended: bool = False  # exact representation metadata + generic deferred intake
    rewrite_domains: bool = False  # experimental cofactor, native validation required
    simplify_suffix: bool = False  # exact structural cost gate on new CNF
    prune_affine: bool = False  # optional, semantic redundancy (not general UP guarantee)
    # Eager mode uses the same planner, but does not rescan large connected graphs.
    eager_history_rows: int = 16
    eager_work: int = 4000
    v4: bool = False  # bounded guarded affine partition analysis


@dataclass(frozen=True, slots=True)
class Entry:
    row: Row
    # A direct two-primary-order-ladder relation, with no public aux side effects.
    order: bool = False
    # Only ordinary unconditional hard assertions can be premises.
    hard: bool = True
    # Set for guarded/reified/soft/opaque semantic entries. Always retain them.
    label: str = ""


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
        if d.vals is None:
            result.append(Domain(a, b))
        else:
            vs = tuple(v for v in d.vals if a <= v <= b)
            if not vs:
                return None, True, work
            result.append(Domain.finite(vs))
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
        self.incidence = defaultdict(list)
        self.tables = []
        self.distinct = []
        self.internal = set()
        self.epoch = 0
        self.inconsistent = False
        self.ranges = {}

    def atom(self, d):
        if d.lo > d.hi:
            raise ValueError("invalid domain")
        i = len(self.declared)
        self.declared.append(d)
        self.domains.append(d)
        self.epoch += 1
        return i

    def _record(self, e):
        if not e.hard:
            return
        k = len(self.rows)
        self.rows.append(e)
        r = e.row
        old = self.ranges.get(r.a)
        lo, hi = r.lo, r.hi
        if old is not None:
            if old.lo is not None:
                lo = old.lo if lo is None else max(lo, old.lo)
            if old.hi is not None:
                hi = old.hi if hi is None else min(hi, old.hi)
        self.ranges[r.a] = Row(r.a, lo, hi)
        if lo is not None and hi is not None and lo > hi:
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
        a = d.lo if lo is None else max(d.lo, lo)
        b = d.hi if hi is None else min(d.hi, hi)
        if a > b:
            self.inconsistent = True
            self.epoch += 1
            return
        if d.vals is not None:
            vals = tuple(v for v in d.vals if a <= v <= b)
            if not vals:
                self.inconsistent = True
                self.epoch += 1
                return
            nd = Domain.finite(vals)
        else:
            nd = Domain(a, b)
        if nd != d:
            self.domains[i] = nd
            self.epoch += 1

    def record_table(self, x, y, pairs):
        self.tables.append((x, y, tuple(pairs)))
        self.epoch += 1

    def record_distinct(self, variables):
        self.distinct.append(tuple(variables))
        self.epoch += 1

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
            for k in reversed(self.incidence[i]):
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
        self, entries, policy=Policy(), *, eager=False, baseline_mask=None, v4_eos=(), v4_guarded=()
    ):
        es = tuple(entries)
        stats = Counter()
        keep = tuple(True for _ in es)
        # Unsupported or scoped rows cannot be learned. They are always retained.
        hard = [e for e in es if e.hard]
        if self.inconsistent:
            return Plan(self.epoch, es, keep, {}, {}, True, {"prior_conflict": 1})
        terms = sum(len(e.row.a) + 1 for e in hard)
        if not hard or terms > policy.max_terms:
            return Plan(self.epoch, es, keep, {}, {}, False, {"skipped_large": int(bool(hard))})
        atoms = {i for e in hard for i, _ in e.row.a}
        hist, atoms, hwork = self._history(
            atoms,
            policy.eager_history_rows if eager else policy.history_rows,
            min(policy.max_terms - terms, policy.eager_work if eager else policy.max_terms),
        )
        stats["history_rows"] = len(hist)
        stats["history_work"] = hwork
        work = policy.eager_work if eager else policy.work
        # Optional definition graph: only explicit registered relations, only in batch.
        # No guessing of nonlinear definitions from SAT clauses.
        tables = []
        distinct = []
        if policy.finite and not eager:
            relwork = 0
            selected_tables = set()
            selected_distinct = set()
            for _ in range(3):
                before = len(atoms)
                for j, (x, y, p) in enumerate(self.tables):
                    relwork += 1 + len(p)
                    if relwork > policy.max_terms:
                        break
                    if j not in selected_tables and (x in atoms or y in atoms):
                        tables.append((x, y, p))
                        atoms.update((x, y))
                        selected_tables.add(j)
                for j, v in enumerate(self.distinct):
                    relwork += len(v) + 1
                    if relwork > policy.max_terms:
                        break
                    if j not in selected_distinct and any(i in atoms for i in v):
                        distinct.append(v)
                        atoms.update(v)
                        selected_distinct.add(j)
                if before == len(atoms) or relwork > policy.max_terms:
                    break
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
            algebra=policy.algebra and not eager,
            finite=policy.finite and not eager,
            congruence=True,
        )
        for r in rows:
            en.learn(r)
        for x, y, p in tables:
            en.add_table(ren[x], ren[y], p)
        for v in distinct:
            en.add_distinct(ren[i] for i in v)
        derived = []
        if policy.projection and not eager:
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
        if policy.v4 and not eager and v4_eos and v4_guarded:
            from .v4 import Policy as V4Policy, infer as infer_v4

            v4_domains = list(self.domains)
            for i, d in zip(ids, en.d):
                v4_domains[i] = d
            analysis = infer_v4(
                v4_domains,
                (e.row for e in tuple(hist) + es if e.hard),
                eos=v4_eos,
                guarded=v4_guarded,
                policy=V4Policy(
                    work=min(work // 2, 100_000), partitions=True, cover=False, lattice=False
                ),
            )
            stats.update({"v4_" + k: v for k, v in analysis.stats.items()})
            stats["v4_conflict"] = int(analysis.conflict)
            if not analysis.conflict:
                for i, d in enumerate(analysis.domains):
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
        if policy.prune_affine and not eager:
            from .redundancy import prune

            keep, info = prune(es, keep, hist, budget=min(work // 4, policy.graph_work))
            stats.update(info)
        clipped = {}
        if policy.clip_orders and not eager:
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
        mn = sum(a * (self.domains[i].lo if a >= 0 else self.domains[i].hi) for i, a in row.a)
        mx = sum(a * (self.domains[i].hi if a >= 0 else self.domains[i].lo) for i, a in row.a)
        # Exact same-expression bounds from an incidence list, capped for hot path.
        known = self.ranges.get(row.a)
        if known is not None:
            if known.lo is not None:
                mn = max(mn, known.lo)
            if known.hi is not None:
                mx = min(mx, known.hi)
        if mn > mx:
            return "INCONSISTENT"
        if row.lo is not None and row.hi is not None and row.lo > row.hi:
            return "FALSE"
        if (row.lo is not None and mx < row.lo) or (row.hi is not None and mn > row.hi):
            return "FALSE"
        if (row.lo is None or mn >= row.lo) and (row.hi is None or mx <= row.hi):
            return "TRUE"
        return "UNKNOWN"

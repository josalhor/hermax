"""Eager subtour encoders. No Hermax or third-party dependency.

Inputs are SCC vertices, internal arc selectors (signed DIMACS or bool),
rank bounds and boundary selectors. All generated clauses are local.
"""

from dataclasses import dataclass
from heapq import heappop, heappush

from .adaptive import (
    boundary_groups,
    choose_balanced,
    order_layout,
    plan_ce,
    rank_domains,
)


# A local CNF builder. Python bools are constants, never DIMACS IDs.
def neg(x):
    return not x if isinstance(x, bool) else -x


class BudgetExceeded(Exception):
    pass


@dataclass
class Plan:
    strategy: str
    rows: list
    base: int
    top: int
    literal_count: int

    @property
    def auxiliary_count(self):
        return self.top - self.base

    def iter_materialized(self, fresh):
        """Remap rows without retaining a second Python CNF."""
        mapping = {i: fresh() for i in range(self.base + 1, self.top + 1)}
        base = self.base
        return (
            tuple(mapping[x] if x > base else -mapping[-x] if x < -base else x for x in row)
            for row in self.rows
        )

    def materialize(self, fresh):
        """Remap virtual auxiliary IDs to real model-owned DIMACS IDs."""
        return list(self.iter_materialized(fresh))


class _CircuitArcClauseBuilder:
    def __init__(self, base):
        self.base = self.top = base
        self.rows = []
        self.literal_count = 0

    def fresh(self):
        self.top += 1
        return self.top

    def add(self, *lits):
        row = {}
        for x in lits:
            if x is True:
                return
            if x is False:
                continue
            if neg(x) in row:
                return
            row[x] = None
        self.rows.append(tuple(row))
        self.literal_count += len(row)

    def and2(self, a, b):
        if a is False or b is False:
            return False
        if a is True:
            return b
        if b is True or a == b:
            return a
        if a == -b:
            return False
        c = self.fresh()
        self.add(-c, a)
        self.add(-c, b)
        self.add(c, neg(a), neg(b))
        return c

    def xor2(self, a, b):
        if a is False:
            return b
        if b is False:
            return a
        if a is True:
            return neg(b)
        if b is True:
            return neg(a)
        if a == b:
            return False
        if a == -b:
            return True
        c = self.fresh()
        self.add(-a, -b, -c)
        self.add(a, b, -c)
        self.add(a, -b, c)
        self.add(-a, b, c)
        return c

    def imply_equal(self, gate, a, b):
        self.add(neg(gate), neg(a), b)
        self.add(neg(gate), a, neg(b))

    def plan(self, strategy):
        return Plan(strategy, self.rows, self.base, self.top, self.literal_count)


def _bound(cnf, bits, limit, upper):
    """Forbid the first differing bit that violates an integer bound."""
    prefix = []
    for i in reversed(range(len(bits))):
        bit = bits[i]
        one = bool(limit & (1 << i))
        if upper and not one:
            cnf.add(*prefix, neg(bit))
        if not upper and one:
            cnf.add(*prefix, bit)
        prefix.append(neg(bit) if one else bit)


def _binary_bits(cnf, vertices, bounds, width):
    ranks = {}
    for u in vertices:
        lo, hi = bounds[u]
        if not 0 <= lo <= hi < (1 << width):
            raise ValueError("Invalid rank interval")
        # Constant common high-order prefix, not merely equal endpoint bits.
        variable_width = (lo ^ hi).bit_length()
        bits = [cnf.fresh() if i < variable_width else bool(lo & (1 << i)) for i in range(width)]
        ranks[u] = bits
        _bound(cnf, bits, lo, False)
        _bound(cnf, bits, hi, True)
    return ranks


def _pin(cnf, bits, gate, value):
    for i, b in enumerate(bits):
        cnf.add(neg(gate), b if value & (1 << i) else neg(b))


def _binary_distance(cnf, vertices, arcs, bounds, entries, exits):
    """Selected internal arc implies non-wrapping rank[v] = rank[u]+1.

    Correct for the circuit's degree + SCC constraints (not arbitrary DAGs).
    """
    width = max(1, (len(vertices) - 1).bit_length())
    bits = _binary_bits(cnf, vertices, bounds, width)
    for u, gate in entries:
        _pin(cnf, bits[u], gate, 0)
    for u, gate in exits:
        _pin(cnf, bits[u], gate, len(vertices) - 1)
    increments = {}
    for (u, v), gate in arcs.items():
        if u not in increments:
            carry = True
            nxt = []
            for bit in bits[u]:
                nxt.append(cnf.xor2(bit, carry))
                carry = cnf.and2(bit, carry)
            increments[u] = nxt, carry
        nxt, overflow = increments[u]
        cnf.add(neg(gate), neg(overflow))
        for a, b in zip(nxt, bits[v]):
            cnf.imply_equal(gate, a, b)


def _unary(cnf, vertices, arcs, bounds):
    """Encode bounded ranks with unary thresholds."""
    ranks = {}
    for u in vertices:
        lo, hi = bounds[u]
        bits = {t: cnf.fresh() for t in range(lo + 1, hi + 1)}
        for t in range(lo + 2, hi + 1):
            cnf.add(-bits[t], bits[t - 1])
        ranks[u] = bits

    def ge(u, t):
        lo, hi = bounds[u]
        return True if t <= lo else False if t > hi else ranks[u][t]

    for (u, v), gate in arcs.items():
        lo, hi = bounds[u]
        for t in range(lo, hi + 1):
            cnf.add(neg(gate), neg(ge(u, t)), ge(v, t + 1))


def _compact_order(cnf, vertices, arcs, domains, entries=(), exits=()):
    """Order encoding with exact-rank holes and endpoint literal reuse.

    If both boundary lists are supplied, assumes one Hamiltonian segment
    under the circuit's existing degree and SCC constraints. Otherwise
    works as ordinary bounded acyclicity. No IntVar dependency.
    """
    if any(not domains[u] for u in vertices):
        cnf.add()
        return
    boundary = bool(entries and exits)
    start, end = boundary_groups(entries), boundary_groups(exits)
    ranks = {}
    last = len(vertices) - 1

    def equiv_or(x, gates):
        # x iff OR(gates). Single literals can be substituted directly.
        for g in gates:
            cnf.add(neg(g), x)
        cnf.add(neg(x), *gates)

    for u in vertices:
        domain = domains[u]
        length = len(domain)
        # Threshold indexed by feasible rank, including true/false sentinels.
        bits = [True]
        for i in range(1, length):
            alias = None
            if boundary and i == 1 and domain[0] == 0 and len(start[u]) == 1:
                alias = neg(start[u][0])
            if (
                boundary
                and i == length - 1
                and domain[-1] == last
                and len(end[u]) == 1
                and alias is None
            ):
                alias = end[u][0]
            bits.append(cnf.fresh() if alias is None else alias)
        bits.append(False)
        ranks[u] = bits
        for i in range(2, length):
            cnf.add(neg(bits[i]), bits[i - 1])
        if boundary:
            is_first = neg(bits[1]) if domain[0] == 0 else False
            is_last = bits[-2] if domain[-1] == last else False
            equiv_or(is_first, start[u])
            equiv_or(is_last, end[u])
    # Only emit strongest nontrivial threshold implication for each head
    # threshold. Omitted clauses follow by UP through the monotone chain.
    # Fast path avoids dictionary creation for ordinary nonalias clauses.
    for gate, u, i, v, j in order_layout(vertices, arcs, domains):
        cnf.add(neg(gate), neg(ranks[u][i]), ranks[v][j])


def _binary_order(cnf, vertices, arcs):
    """Strict ordering, valid on arbitrary DAGs and VEE shortcut arcs."""
    if not arcs:
        return
    width = max(1, (len(vertices) - 1).bit_length())
    bits = {u: [cnf.fresh() for _ in range(width)] for u in vertices}
    for (u, v), gate in arcs.items():
        # A witness says all higher bits equal. Only one-way implications
        # are needed: if comparison is active, every equal prefix propagates.
        prefix = gate
        for i in reversed(range(width)):
            a, b = bits[u][i], bits[v][i]
            cnf.add(neg(prefix), -a, b)
            if i == 0:
                cnf.add(neg(prefix), a, b)
                cnf.add(neg(prefix), -a, -b)
            else:
                next_prefix = cnf.fresh()
                cnf.add(neg(prefix), a, b, next_prefix)
                cnf.add(neg(prefix), -a, -b, next_prefix)
                prefix = next_prefix


def _vee(cnf, vertices, arcs, hybrid=False, schedule=None):
    """One-way reachability shortcut clauses; optional binary order residual."""
    outgoing = {u: {} for u in vertices}
    incoming = {u: set() for u in vertices}
    for (u, v), gate in arcs.items():
        if gate is False:
            continue
        if u == v:
            cnf.add(neg(gate))
            continue
        outgoing[u][v] = gate
        incoming[v].add(u)
    live = set(vertices)
    shortcuts = set()
    heap = []
    version = {u: 0 for u in vertices}

    def push(u):
        version[u] += 1
        heappush(heap, (len(incoming[u]) * len(outgoing[u]), u, version[u]))

    if schedule is None:
        for u in vertices:
            push(u)
    planned = iter(schedule) if schedule is not None else None
    while live:
        if planned is not None:
            v = next(planned, None)
            if v is None:
                break
            cost = len(incoming[v]) * len(outgoing[v])
        else:
            cost, v, stamp = heappop(heap)
            if v not in live or stamp != version[v]:
                continue
        # Engineering heuristic: stop when this step is more expensive
        # than a rough binary-order residual cost per eliminated vertex.
        if hybrid and cost > 4 * max(1, (len(live) - 1).bit_length()):
            break
        ins = sorted(incoming[v])
        outs = sorted(outgoing[v])
        for u in ins:
            a = outgoing[u][v]
            for w in outs:
                b = outgoing[v][w]
                if u == w:
                    cnf.add(neg(a), neg(b))
                else:
                    if (u, w) not in shortcuts:
                        # A shortcut is reachability, NOT the original arc.
                        # Existing original selectors must not be forced by it.
                        old = outgoing[u].get(w, False)
                        if old is not True:
                            outgoing[u][w] = cnf.fresh()
                            cnf.add(neg(old), outgoing[u][w])
                        incoming[w].add(u)
                        shortcuts.add((u, w))
                    cnf.add(neg(a), neg(b), outgoing[u][w])
        for u in ins:
            del outgoing[u][v]
        for w in outs:
            incoming[w].remove(v)
        live.remove(v)
        if planned is None:
            for u in sorted(set(ins) | set(outs)):
                push(u)
    if live:
        residual = {(u, v): x for u in sorted(live) for v, x in outgoing[u].items()}
        _binary_order(cnf, sorted(live), residual)


def _boundary_index(boundary):
    """Index boundary positions without deduplicating selectors."""
    index = {}
    for i, (u, gate) in enumerate(boundary):
        if gate is not False:
            index.setdefault(u, []).append(i)
    return index


def _component_boundary(boundary, index, vertices):
    # Sparse components can retrieve their own arcs. Keep the original
    # scan for dense components, and preserve the original row order.
    if len(vertices) * 2 >= len(boundary):
        return boundary
    positions = [i for u in vertices for i in index.get(u, ())]
    if len(positions) * 2 >= len(boundary):
        return boundary
    return (boundary[i] for i in sorted(positions))


def _ce(cnf, schedule, entries=(), exits=(), path=False, pins=False):
    """Every directed cycle contains the first anchor removed from it.
    Propagate reachability forward from that anchor and forbid return.
    Full UP for cycle detection and one-edge cycle closing (distinct gates).
    """
    boundaries = (
        ((entries, _boundary_index(entries), True), (exits, _boundary_index(exits), False))
        if path or pins
        else ()
    )
    for anchor, vertices, edges in schedule.steps:
        if anchor is None:
            if vertices:
                cnf.add(*(neg(g) for _, _, g in edges))
            else:
                for _, _, g in edges:
                    cnf.add(neg(g))
            continue
        reach = {v: cnf.fresh() for v in vertices if v != anchor}
        # These rows are normalized by construction: reachability IDs are
        # fresh and distinct from every original literal; u!=v.
        block = []
        for u, v, g in edges:
            prefix = () if g is True else (-g,)
            if u == anchor:
                row = (*prefix, reach[v])
            elif v == anchor:
                row = (*prefix, -reach[u])
            else:
                row = (*prefix, -reach[u], reach[v])
            block.append(row)
            if path and u != anchor and v != anchor:
                # Selected consecutive vertices cannot straddle the anchor.
                block.append((*prefix, reach[u], -reach[v]))
        cnf.rows.extend(block)
        cnf.literal_count += sum(map(len, block))
        for boundary, index, first in boundaries:
            for u, g in _component_boundary(boundary, index, vertices):
                if g is False:
                    continue
                if u == anchor:
                    for b in reach.values():
                        cnf.add(neg(g), b if first else -b)
                elif u in reach:
                    cnf.add(neg(g), -reach[u] if first else reach[u])


def _cycles(cnf, vertices, arcs, work_limit=100_000):
    """Enumerate simple cycles once (smallest vertex is the start).

    Bounded by DFS work, not only number of emitted clauses.
    """
    adj = {u: [] for u in vertices}
    for (u, v), gate in arcs.items():
        if gate is not False:
            adj[u].append((v, gate))
    work = 0
    for start in sorted(vertices):
        path = {start}
        gates = []
        stack = [(start, iter(adj[start]))]
        while stack:
            u, it = stack[-1]
            item = next(it, None)
            if item is None:
                stack.pop()
                path.remove(u)
                if gates:
                    gates.pop()
                continue
            work += 1
            if work_limit is not None and work > work_limit:
                raise BudgetExceeded("cycle enumeration work limit")
            v, gate = item
            if v == start:
                # Two-cycles already handled in the original encoder, but
                # retain them here so the standalone encoding is complete.
                cnf.add(*(neg(x) for x in (*gates, gate)))
            elif v > start and v not in path:
                path.add(v)
                gates.append(gate)
                stack.append((v, iter(adj[v])))


def plan_component(
    vertices, arcs, bounds, entries=(), exits=(), *, strategy="auto", cycle_work_limit=100_000
):
    """Plan an encoding without allocating ANY real model variables.

    arcs maps (u,v) to signed DIMACS or bool. entries/exits contain
    (vertex, selector) pairs for inter-SCC edges. Supply both lists only
    with degree and boundary constraints enforcing a single path through
    the component. Omit them when encoding acyclicity alone. bounds maps
    each vertex to (lo, hi).
    Explicit 'cycles' is complete or raises BudgetExceeded; no partial CNF.
    """
    vertices = tuple(sorted(vertices))
    arcs = {edge: x for edge, x in arcs.items() if x is not False}
    entries, exits = tuple(entries), tuple(exits)
    all_lits = list(arcs.values()) + [x for _, x in (*entries, *exits)]
    base = max((abs(x) for x in all_lits if not isinstance(x, bool)), default=0)

    domains = None

    def get_domains():
        nonlocal domains
        if domains is None:
            domains = rank_domains(vertices, arcs, bounds, entries, exits)
        return domains

    def make(kind, schedule=None):
        cnf = _CircuitArcClauseBuilder(base)
        if kind == "binary":
            _binary_distance(cnf, vertices, arcs, bounds, entries, exits)
        elif kind == "unary":
            _unary(cnf, vertices, arcs, bounds)
        elif kind == "compact_order":
            _compact_order(cnf, vertices, arcs, get_domains(), entries, exits)
        elif kind in {"ce", "ce_path", "ce_pins"}:
            _ce(
                cnf,
                schedule if schedule is not None else plan_ce(vertices, arcs),
                entries,
                exits,
                path=(kind == "ce_path" and bool(entries and exits)),
                pins=(kind == "ce_pins" and bool(entries and exits)),
            )
        elif kind == "vee_planned":
            _vee(cnf, vertices, arcs, schedule=schedule.steps)
        elif kind == "binary_order":
            _binary_order(cnf, vertices, arcs)
        elif kind in {"vee", "hybrid"}:
            _vee(cnf, vertices, arcs, hybrid=(kind == "hybrid"))
        elif kind == "cycles":
            _cycles(cnf, vertices, arcs, cycle_work_limit)
        else:
            raise ValueError(f"Unknown subtour strategy: {kind}")
        return cnf.plan(kind)

    if strategy == "auto":
        d = get_domains()
        if any(not d[u] for u in vertices):
            return make("compact_order")
        kind, schedule = choose_balanced(vertices, arcs, d, entries, exits)
        return make(kind, schedule=schedule)

    return make(strategy)


def append_component_rows(
    model,
    rows,
    component,
    available,
    component_of,
    index,
    lower,
    remaining,
    *,
    strategy="auto",
    stats=None,
    cycle_work_limit=100_000,
):
    """Bridge to the supplied Hermax _encode() implementation.

    Call only after the degree constraints and component pruning. Every row
    is appended locally, so the existing only_if() gates the entire fragment.
    No model-owned definitions are published by this helper.
    """

    def dim(x):
        return x if isinstance(x, bool) else model._lit_to_dimacs(x)

    # The caller indexes internal and boundary arcs by component.
    arcs, entries, exits = {}, [], []
    for (u, v), x in available.items():
        a, b = component_of[u] == index, component_of[v] == index
        if a and b:
            arcs[u, v] = dim(x)
        elif b:
            entries.append((v, dim(x)))
        elif a:
            exits.append((u, dim(x)))
    last = len(component) - 1
    bounds = {u: (lower[u], last - remaining[u]) for u in component}
    plan = plan_component(
        component,
        arcs,
        bounds,
        entries,
        exits,
        strategy=strategy,
        cycle_work_limit=cycle_work_limit,
    )
    rows.extend(plan.iter_materialized(lambda: model._lit_to_dimacs(model.fresh_internal_bool())))
    if stats is not None:
        stats.append(
            dict(
                strategy=plan.strategy,
                vertices=len(component),
                arcs=len(arcs),
                auxiliaries=plan.auxiliary_count,
                clauses=len(plan.rows),
                literals=plan.literal_count,
            )
        )
    return plan.strategy

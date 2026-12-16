"""Bounded semantic inference over hard rows and trusted guarded definitions.
This does not commit facts, rewrite native constraints, allocate IDs or enforce
anything. All metadata must describe hard constraints/exact definitions.
"""

from dataclasses import dataclass
from collections import defaultdict, Counter
from .engine import Row, Domain, Engine, Exhausted
from .partition import Block, PartitionEngine
from .cover import Cover
from .lattice import Lattice, LatticeEngine

from .guarded import GuardedRow, valid_partition


@dataclass(frozen=True)
class AnalysisPolicy:
    work: int = 400_000
    rounds: int = 4
    partitions: bool = True
    cover: bool = True
    lattice: bool = True
    primes: tuple = ()  # extra cross-row finite-field closure is opt-in
    domain_cap: int = 256
    block_cap: int = 2048
    pivot_cap: int = 16
    cooperation_rounds: int = 3  # maximum exchanges between inference strategies


@dataclass(frozen=True)
class Analysis:
    domains: tuple  # Domain views; hull for large progressions
    lattices: tuple  # exact certified restrictions, not exact feasible value sets
    conflict: bool
    stats: dict


def blocks_from_metadata(eos, guarded, *, work=50_000, cap=2048):
    """eos: trusted hard EO on signed Boolean semantic IDs (id,active value).
    guarded: GuardedRow objects. Only singleton guards, exact integral affine
    definition for every case; unrelated guarded rows are retained by caller.
    No combinatorial subset search. Return a bounded subset of valid blocks.
    """
    idx = defaultdict(list)
    used = 0
    out = []
    seen = set()
    exhausted = False

    def tick(n=1):
        nonlocal used
        if used + n > work:
            raise Exhausted
        used += n

    try:
        for g in guarded:
            tick(1 + len(g.guards) + len(g.row.a))
            if len(g.guards) == 1 and len(g.row.a) <= 2:
                idx[g.guards[0]].append(g.row)
        for eo in eos:
            tick(len(eo) + 1)
            eo = tuple(eo)
            if not valid_partition(eo):
                continue
            guard_ids = {i for i, _ in eo}
            pairs = set()
            lists = [idx.get(g, ()) for g in eo]
            for rs in lists:
                for r in rs:
                    tick()
                    if r.eq and len(r.a) == 2:
                        i, j = (i for i, _ in r.a)
                        if i not in guard_ids and j not in guard_ids:
                            pairs.update(((i, j), (j, i)))
            for x, y in sorted(pairs):
                if len(out) >= cap:
                    raise Exhausted
                cases = []
                ok = True
                for rs in lists:
                    tick(len(rs) + 1)
                    local = []
                    defined = False
                    for r in rs:
                        a = r.a
                        n = len(a)
                        if n and a[0][0] != x and a[0][0] != y:
                            continue
                        if n == 2 and a[1][0] != x and a[1][0] != y:
                            continue
                        local.append(r)
                        if not defined and r.eq:
                            c = b = 0
                            for i, v in a:
                                if i == x:
                                    c = v
                                else:
                                    b = v
                            if b and not c % b and not r.lo % b:
                                defined = True
                    if not defined:
                        ok = False
                        break
                    cases.append(tuple(local))
                if ok:
                    b = Block((x, y), eo, tuple(cases))
                    # avoid both orientations of one block
                    key = (tuple(sorted((x, y))), eo)
                    if key not in seen:
                        out.append(b)
                        seen.add(key)
    except Exhausted:
        exhausted = True
    return tuple(out), dict(intake_work=used, intake_exhausted=int(exhausted))


class _InferenceState:
    """One monotone set of restrictions; large progressions retain exact support.

    Ordinary engines see Domain views. A view is a relaxation, never a
    replacement for a stronger lattice restriction. Only intersections can
    enter this state. Versions count actual removed values, not representation
    changes.
    """

    def __init__(self, domains, policy):
        self.domains = tuple(domains)
        self.cap = policy.domain_cap
        self.lattices = None
        self.version = 0
        self.view_version = 0
        if policy.lattice or any(not isinstance(d, Domain) for d in self.domains):
            self.lattices = tuple(
                Lattice.from_domain(d) if isinstance(d, Domain) else d for d in self.domains
            )
            self.domains = tuple(d.small_domain(self.cap) for d in self.lattices)

    def merge_domains(self, new):
        new = tuple(new)
        if new == self.domains:
            return True
        if self.lattices is not None:
            merged = tuple(
                old if old_view == d else old.intersect(1, 0, d.lo, d.hi, vals=d.vals)
                for old, old_view, d in zip(self.lattices, self.domains, new)
            )
            if any(d is None for d in merged):
                return False
            self.merge_lattices(merged)
            return True
        merged = tuple(
            old if old == d else old.intersect(d.lo, d.hi, d.vals)
            for old, d in zip(self.domains, new)
        )
        if any(d is None for d in merged):
            return False
        if any(old.size != d.size for old, d in zip(self.domains, merged)):
            self.version += 1
            self.view_version += 1
            self.domains = merged
        return True

    def merge_lattices(self, new):
        # LatticeEngine returns restrictions of its input, not a fresh hull.
        if any(old.size != d.size for old, d in zip(self.lattices, new)):
            self.lattices = tuple(new)
            views = tuple(d.small_domain(self.cap) for d in new)
            if views != self.domains:
                self.view_version += 1
                self.domains = views
            self.version += 1

    def result(self, conflict, stats):
        lattices = self.lattices
        if lattices is None:
            lattices = tuple(Lattice.from_domain(d) for d in self.domains)
        return Analysis(self.domains, lattices, conflict, stats)


def infer(domains, rows, *, eos=(), guarded=(), policy=AnalysisPolicy(), engine=None):
    """Bounded cooperation on one monotone domain state.

    An optional, already-saturated ordinary Engine belongs to this analysis
    only. Reuse its rows, relations and caches when advanced deductions change
    its domains. A conflict is returned to the caller, which decides whether
    it is authoritative. No facts are published by this routine.
    """
    state = _InferenceState(domains, policy)
    rows = tuple(rows)
    stats = Counter()
    left = policy.work
    blocks = ()
    if policy.partitions and eos and guarded and left:
        blocks, st = blocks_from_metadata(eos, guarded, work=left // 8, cap=policy.block_cap)
        left -= st["intake_work"]
        stats.update(st)

    def finish(bad=False):
        return state.result(bad, dict(stats, work=policy.work - left))

    # Strategy input is identified by domain and row revisions. A strategy
    # already saturated on the same input need not rebuild its local state.
    row_version = 0
    last = {}
    ordinary_views = tuple(engine.d) if engine is not None else state.domains

    def record(name, result):
        nonlocal left
        left -= result.stats["work"]
        for key, value in result.stats.items():
            stats[name + "_" + key] += value
        stats[name + "_passes"] += 1

    # Cache row-only applicability; no repeated full coefficient scan on a
    # domain-only change. Each strategy consumes only the revisions it sees.
    applicable_revision = -1
    cover = modular_rows = False

    def signature(name):
        revision = state.view_version if name == "cover" else state.version
        return revision, row_version

    for round_index in range(max(1, policy.cooperation_rounds)):
        before = (state.version, row_version)
        if applicable_revision != row_version:
            cost = len(rows) + sum(len(r.a) for r in rows)
            if (policy.cover or policy.lattice) and cost > left:
                break
            if policy.cover or policy.lattice:
                left -= cost
                stats["applicability_work"] += cost
            cover = policy.cover and any(r.eq and len(r.a) >= 3 for r in rows)
            modular_rows = policy.lattice and any(
                r.eq and any(abs(a) > 1 for _, a in r.a) for r in rows
            )
            applicable_revision = row_version
        lattice = policy.lattice and (
            policy.primes or modular_rows or any(d.step > 1 for d in state.lattices)
        )
        for name, enabled in (("partition", bool(blocks)), ("cover", cover), ("lattice", lattice)):
            if not enabled or left < 2 or last.get(name) == signature(name):
                continue
            # Reserve budget for feedback and other strategies. All work is
            # charged to the same advanced-analysis allowance.
            # Pay for strategy setup and the domain exchange as well as its
            # internal propagation. Large inputs cannot trigger free rescans.
            setup = len(state.domains) + len(rows)
            if name == "partition":
                setup += len(blocks)
            elif name == "cover":
                setup += sum(len(r.a) for r in rows)
            if setup + 2 > left:
                continue
            left -= setup
            stats[name + "_setup_work"] += setup
            budget = left // 2
            if name == "partition":
                partition = PartitionEngine(
                    state.domains, rows, blocks, work=budget, rounds=policy.rounds,
                    lattices=state.lattices, domain_cap=policy.domain_cap,
                )
                result = partition.run()
                record(name, result)
                if result.conflict:
                    return finish(True)
                if partition.lattices is not None:
                    state.merge_lattices(partition.lattices)
                if not state.merge_domains(result.domains):
                    return finish(True)
            elif name == "cover":
                ds, bad, st = Cover(state.domains, rows, work=budget).definitions(
                    rounds=policy.rounds, pivot_cap=policy.pivot_cap
                )
                left -= st["work"]
                for key, value in st.items():
                    stats["cover_" + key] += value
                stats["cover_passes"] += 1
                if bad or not state.merge_domains(ds):
                    return finish(True)
            else:
                result = LatticeEngine(
                    state.lattices, rows, work=budget, rounds=policy.rounds, primes=policy.primes
                ).run()
                record(name, result)
                if result.conflict:
                    return finish(True)
                state.merge_lattices(result.domains)
            last[name] = signature(name)

        # Feed new restrictions back into ordinary arithmetic, including
        # equality elimination, tables and AllDifferent. No repeated run if
        # the ordinary view has not changed (e.g. a hidden large progression).
        if state.domains != ordinary_views:
            # Only install changed views. Charge explicit support intersections
            # and any new engine intake before doing the exchange.
            cost = len(state.domains)
            changes = []
            for i, (old, d) in enumerate(zip(ordinary_views, state.domains)):
                if old != d:
                    changes.append((i, d))
                    cost += (len(old.vals) if old.vals is not None else 0)
                    cost += (len(d.vals) if d.vals is not None else 0)
            if engine is None:
                cost += len(rows) + sum(len(r.a) for r in rows)
            if cost + 2 > left:
                break
            left -= cost
            stats["feedback_setup_work"] += cost
            if engine is None:
                engine = Engine(ordinary_views, graph=False)
                for row in rows:
                    engine.learn(row)
            for i, d in changes:
                engine.set_domain(i, d.lo, d.hi, d.vals, why="cooperating inference")
                if engine.conflict:
                    return finish(True)
            old_limit, old_rounds = engine.limit, engine.rounds
            engine.limit = left // 2 if round_index + 1 < policy.cooperation_rounds else left
            engine.rounds = min(old_rounds, policy.rounds)
            try:
                engine.saturate()
            finally:
                engine.limit, engine.rounds = old_limit, old_rounds
            left -= engine.work
            stats["feedback_work"] += engine.work
            stats["feedback_passes"] += 1
            stats["feedback_exhausted"] += int(engine.exhausted)
            if engine.conflict or not state.merge_domains(engine.d):
                return finish(True)
            ordinary_views = tuple(engine.d)
            # If a hull restriction meets a lattice, it may become stronger
            # than the ordinary view. The next exchange can exploit that too.
            updated = tuple(engine.rows.values())
            if updated != rows:
                rows = updated
                row_version += 1

        after = (state.version, row_version)
        stats["cooperation_rounds"] += 1
        if before == after or left < 2:
            break
    return finish()

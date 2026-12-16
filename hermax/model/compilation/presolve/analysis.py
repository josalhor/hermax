"""Bounded semantic inference over hard rows and trusted guarded definitions.
This does not commit facts, rewrite native constraints, allocate IDs or enforce
anything. All metadata must describe hard constraints/exact definitions.
"""

from dataclasses import dataclass
from collections import defaultdict, Counter
from .engine import Row, Domain, Engine, Exhausted
from .partition import Block, PartitionEngine

from .guarded import GuardedRow, valid_partition
from .kernels import Budget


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
    budget = Budget(work)
    out = []
    seen = set()
    exhausted = False

    try:
        for g in guarded:
            budget.tick(1 + len(g.guards) + len(g.row.a))
            if len(g.guards) == 1 and len(g.row.a) <= 2:
                idx[g.guards[0]].append(g.row)
        for eo in eos:
            budget.tick(len(eo) + 1)
            eo = tuple(eo)
            if not valid_partition(eo):
                continue
            guard_ids = {i for i, _ in eo}
            pairs = set()
            lists = [idx.get(g, ()) for g in eo]
            for rs in lists:
                for r in rs:
                    budget.tick()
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
                    budget.tick(len(rs) + 1)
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
    return tuple(out), dict(intake_work=budget.work, intake_exhausted=int(exhausted))


def infer(domains, rows, *, eos=(), guarded=(), policy=AnalysisPolicy(), engine=None):
    """Bounded exchanges with one exact domain representation and row engine.

    Only the final compiler-facing view may relax a large progression. A
    supplied engine is private to this analysis; nothing is committed here.
    """
    domains = tuple(domains)
    rows = tuple(rows)
    stats = Counter()
    left = policy.work
    progressions = policy.lattice or any(d.step > 1 for d in domains)
    cover = policy.cover and any(r.eq and len(r.a) >= 3 for r in rows)
    blocks = ()
    if policy.partitions and eos and guarded and left:
        blocks, st = blocks_from_metadata(eos, guarded, work=left // 8, cap=policy.block_cap)
        left -= st["intake_work"]
        stats.update(st)

    def finish(bad=False):
        return Analysis(tuple(d.small_domain(policy.domain_cap) for d in domains),
                        domains, bad, dict(stats, work=policy.work-left))

    last = None
    for round_index in range(max(1, policy.cooperation_rounds)):
        before = domains, rows
        if blocks and before != last:
            setup = len(domains) + len(rows) + len(blocks)
            if setup + 2 <= left:
                left -= setup
                stats["partition_setup_work"] += setup
                result = PartitionEngine(domains, rows, blocks, work=left//2,
                                         rounds=policy.rounds, progressions=progressions,
                                         domain_cap=policy.domain_cap).run()
                left -= result.stats["work"]
                for key, value in result.stats.items():
                    stats["partition_" + key] += value
                stats["partition_passes"] += 1
                domains = result.domains
                if result.conflict:
                    return finish(True)
                last = domains, rows

        # Exact restrictions feed ordinary arithmetic, tables and AllDifferent
        # without conversion to interval hulls or an extra lattice engine.
        needs_arithmetic = ((progressions or cover) and round_index == 0
                            or domains != before[0]
                            or engine is not None and domains != tuple(engine.d))
        if needs_arithmetic:
            cost = len(domains)
            if engine is None:
                cost += len(rows) + sum(len(r.a) for r in rows)
            else:
                cost += sum(len(d.vals or ()) + len(old.vals or ())
                            for old, d in zip(engine.d, domains) if old != d)
            if cost + 2 > left:
                break
            left -= cost
            stats["feedback_setup_work"] += cost
            if engine is None:
                engine = Engine(domains, graph=False, progressions=progressions,
                                primes=policy.primes, cover=cover, domain_cap=policy.domain_cap)
                for row in rows:
                    engine.learn(row)
            else:
                engine.progressions = progressions
                engine.primes = policy.primes
                engine.cover = cover
                for i, d in enumerate(domains):
                    if d != engine.d[i]:
                        engine.set_domain(i, d.lo, d.hi, d.vals, step=d.step,
                                          residue=d.residue, why="guarded inference")
                        if engine.conflict:
                            return finish(True)
                    elif progressions:
                        # An existing explicit support can itself prove a congruence.
                        q = d.progression()
                        if q != d:
                            engine.set_domain(i, step=q.step, residue=q.residue,
                                              why="explicit support")
            old_limit, old_rounds = engine.limit, engine.rounds
            engine.limit = left//2 if round_index+1 < policy.cooperation_rounds else left
            engine.rounds = min(old_rounds, policy.rounds)
            try:
                engine.saturate()
            finally:
                engine.limit, engine.rounds = old_limit, old_rounds
            left -= engine.work
            stats["feedback_work"] += engine.work
            stats["feedback_passes"] += 1
            stats["feedback_exhausted"] += int(engine.exhausted)
            domains, rows = tuple(engine.d), tuple(engine.rows.values())
            if engine.conflict:
                return finish(True)

        stats["cooperation_rounds"] += 1
        if before == (domains, rows) or left < 2:
            break
    return finish()

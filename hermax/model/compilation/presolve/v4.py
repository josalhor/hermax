"""V4 analysis entry point over the same semantic rows as V2/V3.
This does not commit facts, rewrite native constraints, allocate IDs or enforce
anything. All metadata must describe hard constraints/exact definitions.
"""

from dataclasses import dataclass
from collections import defaultdict, Counter
from .engine import Row, Domain, Exhausted
from .partition import Block
from .affine_partition import AffinePartitionEngine
from .cover import Cover
from .lattice import Lattice, LatticeEngine


@dataclass(frozen=True)
class Guarded:
    guards: tuple
    row: Row


@dataclass(frozen=True)
class Policy:
    work: int = 400_000
    rounds: int = 4
    partitions: bool = True
    cover: bool = True
    lattice: bool = True
    primes: tuple = ()  # extra cross-row finite-field closure is opt-in
    domain_cap: int = 256
    block_cap: int = 2048
    pivot_cap: int = 16


@dataclass(frozen=True)
class Analysis:
    domains: tuple  # legacy Domain views; hull for large progressions
    lattices: tuple  # exact certified restrictions, not exact feasible value sets
    conflict: bool
    stats: dict


def blocks_from_metadata(eos, guarded, *, work=50_000, cap=2048):
    """eos: trusted hard EO on signed Boolean semantic IDs (id,active value).
    guarded: V3 Guarded objects. Only singleton guards, exact integral affine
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
            if len(eo) < 2 or len({i for i, _ in eo}) != len(eo):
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


def infer(domains, rows, *, eos=(), guarded=(), policy=Policy()):
    ds = tuple(domains)
    rows = tuple(rows)
    ls = tuple(Lattice.from_domain(d) if isinstance(d, Domain) else d for d in ds)
    ds = tuple(lattice.small_domain(policy.domain_cap) for lattice in ls)
    stats = Counter()
    left = policy.work

    def finish(bad=False):
        return Analysis(ds, ls, bad, dict(stats, work=policy.work - left))

    def merge(new):
        nonlocal ds, ls
        tmp = []
        for old, d in zip(ls, new):
            q = old.intersect(1, 0, d.lo, d.hi)
            if q is None:
                return False
            if d.vals is not None:
                vs = tuple(v for v in d.vals if q.contains(v))
                if not vs:
                    return False
                q = Lattice.from_domain(Domain.finite(vs))
            tmp.append(q)
        ls = tuple(tmp)
        ds = tuple(lattice.small_domain(policy.domain_cap) for lattice in ls)
        return True

    if policy.partitions and eos and guarded and left:
        blocks, st = blocks_from_metadata(eos, guarded, work=left // 8, cap=policy.block_cap)
        left -= st["intake_work"]
        stats.update(st)
        if blocks:
            p = AffinePartitionEngine(ds, rows, blocks, work=left // 2, rounds=policy.rounds).run()
            left -= p.stats["work"]
            stats.update({"partition_" + k: v for k, v in p.stats.items()})
            if p.conflict or not merge(p.domains):
                return finish(True)
    if policy.cover and left and any(r.eq and len(r.a) >= 3 for r in rows):
        d, bad, st = Cover(ds, rows, work=left // 2).definitions(
            rounds=policy.rounds, pivot_cap=policy.pivot_cap
        )
        left -= st["work"]
        stats.update({"cover_" + k: v for k, v in st.items()})
        if bad or not merge(d):
            return finish(True)
    if (
        policy.lattice
        and left
        and (
            any(r.eq and any(abs(a) > 1 for _, a in r.a) for r in rows)
            or any(lattice.step > 1 for lattice in ls)
            or policy.primes
        )
    ):
        p = LatticeEngine(ls, rows, work=left, rounds=policy.rounds, primes=policy.primes).run()
        left -= p.stats["work"]
        stats.update({"lattice_" + k: v for k, v in p.stats.items()})
        if p.conflict:
            return finish(True)
        ls = p.domains
        ds = tuple(lattice.small_domain(policy.domain_cap) for lattice in ls)
    return finish()

"""Bounded symbolic propagation for guarded affine relations.

Each complete exactly-one block represents a union of affine images of integer
progressions. Cross-row activity combines disjoint blocks without enumerating
the numeric span. Only hard implications and trusted guard partitions enter.
"""
from dataclasses import dataclass
from collections import defaultdict, Counter
from math import gcd

from .engine import Row, Domain, Engine, Exhausted
from .guarded import GuardedRow, valid_partition
from .kernels import Budget, isolate, linear_congruence, residual_bounds


@dataclass(frozen=True)
class Block:
    variables: tuple  # two non-guard semantic integer IDs
    guards: tuple  # ((Boolean id, active value),...) trusted exact-one
    cases: tuple  # tuple of tuples of Row, same order as guards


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
        return c*self.x[0] + d*self.y[0], c*self.x[1] + d*self.y[1]

    def bounds(self, c, d):
        k, b = self.form(c, d)
        return tuple(sorted((k*self.rank.lo+b, k*self.rank.hi+b)))

    def with_rank(self, rank):
        if rank is None:
            return None
        return self if rank == self.rank else Segment(self.case, self.x, self.y, rank)

    def restrict(self, c, d, L, U):
        k, b = self.form(c, d)
        if not k:
            return self if (L is None or b >= L) and (U is None or b <= U) else None
        return self.with_rank(self.rank.intersect(*isolate(
            k, None if L is None else L-b, None if U is None else U-b)))

    def restrict_progressions(self, x, y):
        rank = self.rank
        for (k, b), domain in ((self.x, x), (self.y, y)):
            solution = linear_congruence(k, domain.residue-b, domain.step)
            if solution is None:
                return None
            period, residue = solution
            rank = rank.intersect(step=period, residue=residue)
            if rank is None:
                return None
        return self.with_rank(rank)

    def contains(self, value, which):
        a, b = self.y if which else self.x
        return value == b if not a else (value-b) % a == 0 and self.rank.contains((value-b)//a)


def affine_line(c, d, rhs, domain):
    """Integer solutions of c*x+d*y=rhs, parameterized by x's residue.

    d is nonzero. Return the two affine forms and the parameter's domain.
    A None result means that the equation has no solution in the x hull.
    """
    solution = linear_congruence(c, rhs, abs(d))
    if solution is None:
        return None
    step, residue = solution
    lo, hi = isolate(step, domain.lo-residue, domain.hi-residue)
    if lo > hi:
        return None
    return ((step, residue), (-c*step//d, (rhs-c*residue)//d), Domain(lo, hi))


class PartitionEngine(Budget):
    def __init__(
        self, domains, rows, blocks, *, work=2_000_000, rounds=6, domain_cap=256, pair_cap=4096, holes=False, progressions=False
    ):
        self.d = list(domains)
        self.rows = tuple(rows)
        self.blocks = tuple(blocks)
        super().__init__(work)
        self.rounds = rounds
        self.cap = domain_cap
        self.pair_cap = pair_cap
        self.s = [None] * len(blocks)
        self.stats = Counter()
        self.conflict = False
        self.changed = False
        self.holes = holes
        self.progressions = progressions
        self.neighbors = None

    def _restrict_domain(self, i, lo=None, hi=None, vals=None, *, step=1, residue=0):
        old = self.d[i]
        new = old.intersect(lo, hi, vals, step=step, residue=residue)
        if new is not None and new is not old and self.progressions:
            new = new.progression()
        if new is None:
            self.conflict = True
        elif new.size != old.size:
            self.d[i] = new
            self.changed = True
            self.stats["values_removed"] += old.size - new.size

    def _guard_support(self, b):
        required = None
        active = set()
        for k, (i, v) in enumerate(b.guards):
            d = self.d[i]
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
            self._restrict_domain(i, v, v)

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
        if any(v not in (0, 1) or self.d[i].lo < 0 or self.d[i].hi > 1 for i, v in b.guards):
            raise ValueError("not Boolean")
        if any(i not in ids for case in b.cases for r in case for i, _ in r.a):
            raise ValueError("nonlocal row")

    def enum(self, b):
        self._validate_block(b)
        x, y = b.variables
        dx = self.d[x]
        out = []
        eligible = self._guard_support(b)
        for k, case in enumerate(b.cases):
            self.tick(len(case) + len(b.guards) + 1)
            if k not in eligible:
                continue
            terms = []
            eq = None
            for r in case:
                c = d = 0
                for i, v in r.a:
                    if i == x:
                        c = v
                    else:
                        d = v
                terms.append((c, d, r.lo, r.hi))
                if r.eq and d and (eq is None or
                                   (eq[0] % eq[1] or eq[2] % eq[1])
                                   and not c % d and not r.lo % d):
                    eq = (c, d, r.lo)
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
        d = self.d[i]
        lo = max(lo, d.lo)
        hi = min(hi, d.hi)
        if lo > hi:
            self.conflict = True
            return
        vs = (
            d.vals
            if d.vals is not None
            else (d.small(self.cap) if self.holes and segments is not None else None)
        )
        if vs is not None:
            self.tick(len(vs) * (len(segments) if segments is not None and self.holes else 1))

            def supported(v):
                return segments is None or not self.holes or any(
                    s.contains(v, which) for s in segments)

            self._restrict_domain(i, vals=(v for v in vs if lo <= v <= hi and supported(v)))
            return
        self._restrict_domain(i, lo, hi)

    def share_progression(self, i, segments, c, d):
        """Smallest progression containing the union of affine images."""
        self.tick(len(segments))
        origin = segments[0].bounds(c, d)[0]
        step = 0
        for s in segments:
            k, b = s.form(c, d)
            step = gcd(step, k*s.rank.lo+b-origin)
            if s.rank.lo != s.rank.hi:
                step = gcd(step, k*s.rank.step)
            if step == 1:
                return
        old = self.d[i]
        self.tick(1 + len(old.vals or ()))
        self._restrict_domain(i, step=step or 1, residue=origin)
        if self.d[i].step != old.step:
            self.stats["progressions_shared"] += 1

    def local(self, j):
        b = self.blocks[j]
        ss = self.s[j]
        if ss is None:
            return
        x, y = b.variables
        dx, dy = self.d[x], self.d[y]
        out = []
        self.tick(len(ss) * (len(b.guards) + 2))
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
            if s is not None and self.progressions:
                lx, ly = dx, dy
                if lx.step > 1 or ly.step > 1:
                    self.tick(2)
                    restricted = s.restrict_progressions(lx, ly)
                    if restricted != s:
                        self.stats["progression_restrictions"] += 1
                    s = restricted
            if s is not None:
                out.append(s)
        if not out:
            self.conflict = True
            return
        if out != ss:
            self.changed = True
            self.stats["segments_tightened"] += 1
            self.s[j] = out
        else:
            out = ss
        for i, atom in enumerate((x, y)):
            bs = [s.bounds(1-i, i) for s in out]
            self.bound(atom, min(v[0] for v in bs), max(v[1] for v in bs), out, i)
        if self.progressions and not self.conflict:
            self.share_progression(x, out, 1, 0)
            if not self.conflict:
                self.share_progression(y, out, 0, 1)
        ks = {s.case for s in out}
        self._tight_guards(b, ks)

    def candidates(self):
        # Prioritize cross-row combinations connected by local blocks. No dense
        # all-pairs row generation. Pair cap applies before creating rows.
        inc = defaultdict(list)
        out = list(self.rows)
        seen = set(self.rows)
        pairs = set()
        for j, r in enumerate(self.rows):
            self.tick(len(r.a) + 1)
            if r.eq:
                for i, a in r.a:
                    inc[i].append(j)
        for b, s in zip(self.blocks, self.s):
            if s is None:
                continue
            x, y = b.variables
            for i in inc[x]:
                for j in inc[y]:
                    self.tick()
                    if i == j:
                        continue
                    k = tuple(sorted((i, j)))
                    if k in pairs:
                        continue
                    if len(pairs) >= self.pair_cap:
                        return out
                    pairs.add(k)
                    a, c = (self.rows[t] for t in k)
                    for sign in (-1, 1):
                        self.tick(len(a.a) + len(c.a))
                        rhs = a.lo + sign * c.lo
                        r = Row.make(list(a.a) + [(z, v * sign) for z, v in c.a], rhs, rhs)
                        if r not in seen:
                            out.append(r)
                            seen.add(r)
        self.stats["row_pairs"] = len(pairs)
        return out

    def _matching_block(self, x, co, used, index):
        if self.neighbors is None:
            self.neighbors = defaultdict(dict)
            for u, ids in index.items():
                for j in ids:
                    a, b = self.blocks[j].variables
                    self.neighbors[u].setdefault(b if a == u else a, j)
        nb = self.neighbors.get(x, {})
        scan = nb.keys() if len(nb) < len(co) else co.keys()
        for y in scan:
            self.tick()
            if y not in used and y in nb and y in co:
                return nb[y]
        return None

    def _project_block(self, j, c, d):
        ss = self.s[j]
        self.tick(len(ss))
        bounds = [s.bounds(c, d) for s in ss]
        return (c, d), min(lo for lo, _ in bounds), max(hi for _, hi in bounds)

    def _restrict_block(self, j, vals, L, U):
        ss = self.s[j]
        self.tick(len(ss))
        out = [v for s in ss if (v := s.restrict(*vals, L, U)) is not None]
        if not out:
            self.conflict = True
        elif out != ss:
            self.s[j] = out
            self.changed = True
            self.stats["segments_tightened"] += 1

    def _restrict_singleton(self, i, a, L, U):
        d = self.d[i]
        low, high = isolate(a, L, U)
        self.bound(i, d.lo if low is None else low, d.hi if high is None else high)

    def activity(self, r, index):
        """Disjoint-block activity and residual propagation."""
        co = dict(r.a)
        used = set()
        parts = []
        for x, a in r.a:
            if x in used:
                continue
            j = self._matching_block(x, co, used, index)
            if j is None:
                continue
            u, v = self.blocks[j].variables
            if not self.s[j]:
                self.conflict = True
                return
            vals, lo, hi = self._project_block(j, co[u], co[v])
            parts.append((j, vals, lo, hi))
            used.update((u, v))
        for i, a in r.a:
            if i not in used:
                d = self.d[i]
                lo, hi = sorted((a*d.lo, a*d.hi))
                parts.append((None, (i, a), lo, hi))
        self.tick(len(parts))
        mn = sum(p[2] for p in parts)
        mx = sum(p[3] for p in parts)
        if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
            self.conflict = True
            return
        for j, vals, lo, hi in parts:
            L, U = residual_bounds(r.lo, r.hi, mn, mx, lo, hi)
            if (L is None or L <= lo) and (U is None or U >= hi):
                continue
            if j is None:
                self._restrict_singleton(*vals, L, U)
            else:
                self._restrict_block(j, vals, L, U)
            if self.conflict:
                return

    def run(self):
        try:
            for j, b in enumerate(self.blocks):
                self.tick()
                self.s[j] = self.enum(b)
                if self.s[j] is not None:
                    self.stats["blocks"] += 1
                    self.local(j)
                if self.conflict:
                    break
            if not self.conflict:
                rows = self.candidates()
                idx = defaultdict(list)
                for j, b in enumerate(self.blocks):
                    if self.s[j] is not None:
                        for i in b.variables:
                            idx[i].append(j)
                for _ in range(self.rounds):
                    self.changed = False
                    for j in range(len(self.blocks)):
                        self.local(j)
                        if self.conflict:
                            break
                    if self.conflict:
                        break
                    for r in rows:
                        self.tick(len(r.a) + 1)
                        self.activity(r, idx)
                        if self.conflict:
                            break
                    if self.conflict or not self.changed:
                        break
        except Exhausted:
            self.stats["exhausted"] = 1
        return Result(
            tuple(self.d),
            self.conflict,
            dict(self.stats, work=self.work),
        )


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
            fallback = {}
            for x, y in sorted(pairs):
                if len(out) >= cap:
                    raise Exhausted
                cases = []
                integral = True
                ok = True
                for rs in lists:
                    budget.tick(len(rs) + 1)
                    local = []
                    defined = False
                    integer_slope = False
                    for r in rs:
                        a = r.a
                        n = len(a)
                        if n and a[0][0] != x and a[0][0] != y:
                            continue
                        if n == 2 and a[1][0] != x and a[1][0] != y:
                            continue
                        local.append(r)
                        if r.eq:
                            c = b = 0
                            for i, v in a:
                                if i == x:
                                    c = v
                                else:
                                    b = v
                            if b:
                                defined = True
                                integer_slope |= not c % b and not r.lo % b
                    if not defined:
                        ok = False
                        break
                    integral &= integer_slope
                    cases.append(tuple(local))
                if ok:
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


def infer(domains, rows, *, eos=(), guarded=(), policy=AnalysisPolicy(), engine=None):
    """Bounded exchanges with one exact domain representation and row engine.

    Return exact domains; only native lowering may request a coarser view.
    A supplied engine is private to this analysis; nothing is committed here.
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
        return Result(domains, bad, dict(stats, work=policy.work-left))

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

"""Bounded local disjunction supports and disjoint-block activity propagation.
Only hard EO partitions and hard implications; no recursive search. The caller
must preserve the premises. Partial support enumeration is never used.
"""

from dataclasses import dataclass
from collections import defaultdict, Counter, OrderedDict
from itertools import product
from math import gcd
from bisect import bisect_left, bisect_right
from .engine import Row, Domain, Exhausted, ceildiv


@dataclass(frozen=True)
class Block:
    variables: tuple  # two non-guard semantic integer IDs
    guards: tuple  # ((Boolean id, active value),...) trusted exact-one
    cases: tuple  # tuple of tuples of Row, same order as guards


@dataclass(frozen=True)
class Result:
    domains: tuple
    supports: tuple
    conflict: bool
    stats: dict


class PartitionEngine:
    def __init__(
        self, domains, rows, blocks, *, work=2_000_000, rounds=6, domain_cap=256, pair_cap=4096
    ):
        self.d = list(domains)
        self.rows = tuple(rows)
        self.blocks = tuple(blocks)
        self.limit = work
        self.work = 0
        self.rounds = rounds
        self.cap = domain_cap
        self.pair_cap = pair_cap
        self.s = [None] * len(blocks)
        self.stats = Counter()
        self.conflict = False
        self.changed = False
        self._local_memo = [None] * len(self.blocks)
        self._local_ids = None
        self._projection_cache = OrderedDict()
        self._partner_index = None
        self._partners = {}

    def tick(self, n=1):
        if self.work + n > self.limit:
            raise Exhausted
        self.work += n

    def _install_values(self, i, v):
        # v is a sorted unique subset of the current domain.
        old = self.d[i]
        if not v:
            self.conflict = True
            return
        if len(v) == old.size:
            return
        self.d[i] = Domain(v[0], v[-1], None if len(v) == v[-1] - v[0] + 1 else v)
        self.changed = True
        self.stats["values_removed"] += old.size - len(v)

    def tight(self, i, vals):
        old = self.d[i]
        if isinstance(vals, (set, frozenset)):
            if old.vals is None:
                v = tuple(sorted(x for x in vals if old.lo <= x <= old.hi))
            else:
                v = tuple(sorted(vals.intersection(old.vals)))
        else:
            v = tuple(sorted(set(x for x in vals if old.contains(x))))
        self._install_values(i, v)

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
            old = self.d[i]
            if not old.contains(v):
                self.conflict = True
                continue
            if old.size != 1:
                self.d[i] = Domain(v, v)
                self.changed = True
                self.stats["values_removed"] += old.size - 1

    def _local_state(self, j):
        if self._local_ids is None:
            self._local_ids = [
                tuple(b.variables) + tuple(i for i, _ in b.guards) for b in self.blocks
            ]
        d = self.d
        return tuple(d[i] for i in self._local_ids[j])

    @staticmethod
    def _equation_support(dx, dy, ax, ay, rhs, local, k):
        """Enumerate exactly the same tuples after eliminating y algebraically.

        Normalize the denominator positive, then intersect one integer interval
        and one congruence. No sampling or approximate rounding. Caller charges
        the original enumeration cost before entering this kernel.
        """
        if ay < 0:
            ax, ay, rhs = -ax, -ay, -rhs
        lo, hi = dx.lo, dx.hi
        # Include the y hull, then substitute y=(rhs-ax*x)/ay in each row.
        for c, d, L, U in ((0, 1, dy.lo, dy.hi), *local):
            b = c * ay - d * ax
            t = d * rhs
            L = None if L is None else L * ay - t
            U = None if U is None else U * ay - t
            if b < 0:
                b = -b
                L, U = (None if U is None else -U), (None if L is None else -L)
            if not b:
                if (L is not None and L > 0) or (U is not None and U < 0):
                    return []
                continue
            if L is not None:
                lo = max(lo, ceildiv(L, b))
            if U is not None:
                hi = min(hi, U // b)
            if lo > hi:
                return []
        g = gcd(ax, ay)
        if rhs % g:
            return []
        m = ay // g
        r = 0 if m == 1 else (rhs // g) * pow(ax // g, -1, m) % m
        first = lo + (r - lo) % m
        if dx.vals is None:
            xs = range(first, hi + 1, m)
        else:
            xs = (
                u
                for u in dx.vals[bisect_left(dx.vals, lo) : bisect_right(dx.vals, hi)]
                if (u - r) % m == 0
            )
        if dy.vals is None:
            return [(u, (rhs - ax * u) // ay, k) for u in xs]
        ys = set(dy.vals)
        return [(u, v, k) for u in xs if (v := (rhs - ax * u) // ay) in ys]

    @staticmethod
    def _interval_support(xs, dy, local, k):
        """For a fixed x all local rows cut out a single interval of y.
        Enumerate that interval, not the Cartesian product. Keep x/y order.
        """
        out = []
        ys = dy.vals
        for u in xs:
            lo, hi = dy.lo, dy.hi
            for a, b, L, U in local:
                t = a * u
                if not b:
                    if (L is not None and t < L) or (U is not None and t > U):
                        break
                    continue
                if b > 0:
                    if L is not None:
                        lo = max(lo, ceildiv(L - t, b))
                    if U is not None:
                        hi = min(hi, (U - t) // b)
                else:
                    if U is not None:
                        lo = max(lo, ceildiv(U - t, b))
                    if L is not None:
                        hi = min(hi, (L - t) // b)
                if lo > hi:
                    break
            else:
                vs = (
                    range(lo, hi + 1)
                    if ys is None
                    else ys[bisect_left(ys, lo) : bisect_right(ys, hi)]
                )
                out.extend((u, v, k) for v in vs)
        return out

    def enum(self, b):
        x, y = b.variables
        ids = {x, y}
        dx, dy = self.d[x], self.d[y]
        if (
            x == y
            or len(b.cases) != len(b.guards)
            or len({i for i, _ in b.guards}) != len(b.guards)
            or ids.intersection(i for i, _ in b.guards)
        ):
            raise ValueError("unsupported overlapping partition")
        if any(v not in (0, 1) or self.d[i].lo < 0 or self.d[i].hi > 1 for i, v in b.guards):
            raise ValueError("not Boolean")
        if any(i not in ids for case in b.cases for r in case for i, _ in r.a):
            raise ValueError("nonlocal row")
        a, bb = dx.small(self.cap), dy.small(self.cap)
        if a is None or bb is None:
            return None
        out = []
        eligible = self._guard_support(b)
        dyvals = None if dy.vals is None else set(dy.vals)
        x_ordered = dx.vals is None or tuple(sorted(set(dx.vals))) == dx.vals
        y_ordered = dy.vals is None or tuple(sorted(set(dy.vals))) == dy.vals
        for k, case in enumerate(b.cases):
            if k not in eligible:
                continue
            local = []
            eq = None
            for r in case:
                ax = ay = lastx = lasty = nx = ny = 0
                for i, c in r.a:
                    if i == x:
                        ax += c
                        lastx = c
                        nx += 1
                    else:
                        ay += c
                        lasty = c
                        ny += 1
                local.append((ax, ay, r.lo, r.hi))
                # The reference chooses its defining equation using last
                # coefficients, but validates rows with summed coefficients.
                if eq is None and r.eq and lasty:
                    eq = (lastx, lasty, r.lo, nx <= 1 and ny <= 1)
            if eq is not None:
                ax, ay, rhs, canonical = eq
                self.tick(len(a) * (len(case) + 1))
                if canonical and x_ordered:
                    out.extend(self._equation_support(dx, dy, ax, ay, rhs, local, k))
                    continue

                def candidates(ax=ax, ay=ay, rhs=rhs):
                    for u in a:
                        v, rem = divmod(rhs - ax * u, ay)
                        if not rem:
                            yield u, v

                cand = candidates()
            else:
                self.tick(len(a) * len(bb) * (len(case) + 1))
                if y_ordered:
                    out.extend(self._interval_support(a, dy, local, k))
                    continue
                cand = product(a, bb)
            for u, v in cand:
                if not dy.lo <= v <= dy.hi or (dyvals is not None and v not in dyvals):
                    continue
                for ax, ay, lo, hi in local:
                    total = ax * u + ay * v
                    if (lo is not None and total < lo) or (hi is not None and total > hi):
                        break
                else:
                    out.append((u, v, k))
        return out

    def local(self, j):
        b = self.blocks[j]
        s = self.s[j]
        if s is None:
            return
        x, y = b.variables
        self.tick(len(s) + len(b.guards))
        state = self._local_state(j)
        memo = self._local_memo[j]
        if memo is not None and memo[0] is s and memo[1] == state:
            return
        dx, dy = self.d[x], self.d[y]
        eligible = self._guard_support(b)
        xs = None if dx.vals is None else set(dx.vals)
        ys = None if dy.vals is None else set(dy.vals)
        new = [
            t
            for t in s
            if dx.lo <= (u := t[0]) <= dx.hi
            and dy.lo <= (v := t[1]) <= dy.hi
            and t[2] in eligible
            and (xs is None or u in xs)
            and (ys is None or v in ys)
        ]
        if not new:
            self.conflict = True
            return
        px = {t[0] for t in new}
        py = {t[1] for t in new}
        ks = {t[2] for t in new}
        if len(new) != len(s):
            self.stats["tuples_removed"] += len(s) - len(new)
            self.changed = True
            self.s[j] = new
        else:
            new = s
        self._install_values(x, tuple(sorted(px)))
        self._install_values(y, tuple(sorted(py)))
        self._tight_guards(b, ks)
        if not self.conflict:
            self._local_memo[j] = (new, self._local_state(j))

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
        """Find the reference-order first disjoint block, preserving scan cost.

        For high-degree columns, search the small row support instead of all
        incident blocks. Index positions encode the original logical work.
        """
        incident = index.get(x, ())
        if len(incident) <= 2 * len(co):
            for j in incident:
                self.tick()
                u, v = self.blocks[j].variables
                if u not in used and v not in used and u in co and v in co:
                    return j
            return None
        if self._partner_index is not index:
            self._partner_index = index
            self._partners.clear()
        partners = self._partners.get(x)
        if partners is None:
            partners = {}
            for pos, j in enumerate(incident):
                u, v = self.blocks[j].variables
                y = v if u == x else u
                if y not in partners:
                    partners[y] = (pos, j)
            self._partners[x] = partners
        best = None
        for y in co:
            if y in used:
                continue
            hit = partners.get(y)
            if hit is not None and (best is None or hit[0] < best[0]):
                best = hit
        scans = len(incident) if best is None else best[0] + 1
        # When budget expires mid-scan, the reference charges each successful
        # individual tick; preserve that partial work instead of bulk failing.
        if self.work + scans > self.limit:
            for _ in range(scans):
                self.tick()
        else:
            self.work += scans
        return None if best is None else best[1]

    def activity(self, r, index):
        # Partition row support into disjoint exact/relaxed blocks plus singletons.
        # Each local tuple is a necessary possibility, never an assumed global model.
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
            s = self.s[j]
            self.tick(len(s))
            c, d = co[u], co[v]
            if not s:
                self.conflict = True
                return
            key = (j, c, d)
            cached = self._projection_cache.get(key)
            if cached is not None and cached[0] is s:
                _, vals, lo, hi = cached
                self._projection_cache.move_to_end(key)
            else:
                vals = [c * p + d * q for p, q, k in s]
                lo = min(vals)
                hi = max(vals)
                if 16 <= len(s) <= 512:
                    self._projection_cache[key] = (s, vals, lo, hi)
                    self._projection_cache.move_to_end(key)
                    if len(self._projection_cache) > 256:
                        self._projection_cache.popitem(last=False)
            parts.append((j, vals, lo, hi))
            used.update((u, v))
        for i, a in r.a:
            if i in used:
                continue
            d = self.d[i]
            lo, hi = sorted((a * d.lo, a * d.hi))
            parts.append((None, (i, a), lo, hi))
        self.tick(len(parts))
        mn = sum(p[2] for p in parts)
        mx = sum(p[3] for p in parts)
        if (r.lo is not None and mx < r.lo) or (r.hi is not None and mn > r.hi):
            self.conflict = True
            return
        for j, vals, lo, hi in parts:
            L = None if r.lo is None else r.lo - (mx - hi)
            U = None if r.hi is None else r.hi - (mn - lo)
            if (L is None or L <= lo) and (U is None or U >= hi):
                continue
            if j is not None:
                s = self.s[j]
                self.tick(len(s))
                new = [
                    t for t, v in zip(s, vals) if (L is None or v >= L) and (U is None or v <= U)
                ]
                if len(new) != len(s):
                    self.stats["tuples_removed"] += len(s) - len(new)
                    self.s[j] = new
                    self._local_memo[j] = None
                    self.changed = True
                if not new:
                    self.conflict = True
                    return
            else:
                i, a = vals
                d = self.d[i]
                small = d.size <= self.cap
                if small:
                    self.tick(d.size)
                if small and not a:
                    vs = d.small(self.cap)
                    self.tight(
                        i,
                        (v for v in vs if (L is None or a * v >= L) and (U is None or a * v <= U)),
                    )
                else:
                    low, high = (
                        (None if L is None else ceildiv(L, a), None if U is None else U // a)
                        if a > 0
                        else (None if U is None else ceildiv(U, a), None if L is None else L // a)
                    )
                    lower = d.lo if low is None else max(d.lo, low)
                    upper = d.hi if high is None else min(d.hi, high)
                    if lower > upper:
                        self.conflict = True
                        return
                    if d.vals is None:
                        if (lower, upper) != (d.lo, d.hi):
                            self.d[i] = Domain(lower, upper)
                            self.changed = True
                            self.stats["values_removed"] += d.size - (upper - lower + 1)
                    elif small:
                        self.tight(i, (v for v in d.vals if lower <= v <= upper))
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
            tuple(None if s is None else tuple(s) for s in self.s),
            self.conflict,
            dict(self.stats, work=self.work),
        )

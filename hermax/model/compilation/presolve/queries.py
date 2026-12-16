"""Exact bounded arithmetic queries over caller-selected premises.

No facts are learned here. The caller owns domain provenance and determines
which witnesses are admissible, especially when deleting constraints.
"""
from collections import defaultdict, deque
from math import lcm
from itertools import chain
from fractions import Fraction

from .kernels import Budget, Exhausted, activity, coeff, covers_bounds, intersect_bounds, bounded_equality, learn_equality, comparison_bounds, eliminate


def interval_bounds(terms, domains, known=None):
    lo, hi = activity(terms, domains)
    return (lo, hi) if known is None else intersect_bounds(lo, hi, known.lo, known.hi)


def classify(row, lo, hi):
    """Classify a query from certified activity bounds."""
    if lo > hi:
        return "INCONSISTENT"
    if row.lo is not None and row.hi is not None and row.lo > row.hi:
        return "FALSE"
    if (row.lo is not None and hi < row.lo) or (row.hi is not None and lo > row.hi):
        return "FALSE"
    return "TRUE" if covers_bounds(lo, hi, row.lo, row.hi) else "UNKNOWN"


def simplify_affine(terms, domains, op, rhs):
    """Exact local cofactor under declared domains; no inferred premises."""
    from .engine import Row
    lo, hi = activity(terms, domains)
    lower, upper = comparison_bounds(op, rhs)
    answer = classify(Row(terms, lower, upper), lo, hi)
    if answer != "UNKNOWN":
        return (answer == "TRUE") != (op == "!=")
    if op in ("==", "!="):
        return None
    sign, demand = (1, lower-lo) if lower is not None else (-1, hi-upper)
    if not any(domains[i].size > 1 and abs(a) > demand for i, a in terms):
        return None
    reduced = tuple((i, (min(abs(a), demand) * (1 if a > 0 else -1)
                         if domains[i].size > 1 else a)) for i, a in terms)
    base = activity(((i, sign*a) for i, a in reduced), domains)[0]
    return reduced, ">=" if sign == 1 else "<=", sign*(base+demand)


def substitute_rows(rows, history, widths, *, work=30000):
    """Cost-filtered equality substitution on an ordered retained conjunction.

    History yields committed equalities incident to an atom. The prefix index
    contains only rows that remain enforced (possibly in equivalent form).
    None marks an excluded row. Widths are an encoding-cost heuristic, not
    a premise. Never introduce a column absent from the original row.
    """
    from .engine import Row
    meter = Budget(work)
    prior = defaultdict(lambda: deque(maxlen=8))

    def cost(r):
        return (sum(widths[i]*abs(a) for i, a in r.a),
                sum(widths[i] for i, a in r.a),
                max((abs(a) for _, a in r.a), default=0))

    for k, original in enumerate(rows):
        if not meter.charge(1):
            return
        if original is None:
            continue
        r = original
        try:
            if len(r.a) >= 3:
                best = cost(r)
                seen = set()
                support = dict(original.a)
                for i, a in original.a:
                    for q in chain(prior[i], history(i)):
                        meter.tick(1)
                        if (q, i) in seen:
                            continue
                        seen.add((q, i))
                        if not q.eq or not 1 <= len(q.a) <= 16 or not all(j in support for j, _ in q.a):
                            continue
                        meter.tick(len(q.a)+len(original.a))
                        b = dict(q.a).get(i)
                        if not b:
                            continue
                        candidate = eliminate(Row, original, q, a, b)
                        if (candidate.lo is not None and candidate.hi is not None
                                and not candidate.eq):
                            continue
                        c = cost(candidate)
                        if c[0] < best[0] and c[1] <= best[1] and c[2] <= best[2]:
                            r, best = candidate, c
                if r != original:
                    yield k, r
            if original.eq and 1 <= len(original.a) <= 16:
                for i, _ in original.a:
                    prior[i].append(original)
        except Exhausted:
            return


def sides(row):
    if not 1 <= len(row.a) <= 32:
        return
    if any(abs(a).bit_length() > 64 for _, a in row.a):
        return
    if row.lo is not None and abs(row.lo).bit_length() <= 64:
        yield row.a, row.lo
    if row.hi is not None and abs(row.hi).bit_length() <= 64:
        yield tuple((i, -a) for i, a in row.a), -row.hi


def pack_disjoint(candidates):
    """Greedily combine independently certified gains on disjoint supports."""
    used = set()
    gain = Fraction(0)
    witnesses = []
    for value, ids, token in sorted(candidates, key=lambda x: (-x[0], x[2])):
        if used.isdisjoint(ids):
            used.update(ids)
            gain += value
            witnesses.append(token)
    return gain, tuple(witnesses)


class WitnessBounds(Budget):
    """Box bounds strengthened by bounded row combinations and disjoint packing.

    A token identifies a premise. The query checks admissibility at use time,
    so a removed row never witnesses later deletion. Budget exhaustion returns
    the best complete bound, or None if even the box query cannot be charged.
    """
    def __init__(self, domains, *, budget=20000):
        self.domains = domains
        super().__init__(budget)
        self.index = defaultdict(list)

    def add(self, row, token=None):
        for a, b in sides(row):
            if not self.charge(len(a)):
                return False
            witness = (token, a, b)
            for i, c in a:
                self.index[i, c > 0].append((witness, c))
        return True

    def lower_bound(self, target, *, goal=None, admissible=lambda token: True):
        return self._lower_bound(coeff(target), goal=goal, admissible=admissible)

    def _lower_bound(self, target, *, goal=None, admissible=lambda token: True):
        limit = min(self.limit, self.work + 1200)
        if self.work + len(target) > limit:
            return None
        self.work += len(target)
        box = best = activity(target, self.domains)[0]
        if goal is not None and best > goal:
            return best

        def candidates(a, offset):
            seen = set()
            for i, c in a.items():
                for (j, w, d), v in self.index.get((i, c > 0), ()):
                    if self.work >= limit:
                        return
                    self.work += 1
                    if not admissible(j):
                        continue
                    factor = Fraction(c) / v  # positive by index construction
                    key = (j, w, d, factor)
                    if key in seen:
                        continue
                    seen.add(key)
                    charge = 2 * (len(a) + len(w)) + 1
                    if self.work + charge > limit:
                        return
                    self.work += charge
                    residual = dict(a)
                    cancels = True
                    for p, q in w:
                        z = residual.get(p, 0) - factor * q
                        if z:
                            residual[p] = z
                            cancels = False
                        else:
                            residual.pop(p, None)
                    constant = offset + factor * d
                    value = activity(residual.items(), self.domains)[0] + constant
                    yield value, residual, constant, w if cancels else None
                    if len(seen) >= 16:
                        return

        # First try one witness, then the best few residuals with a second.
        # Even a non-improving first step may enable cancellation in the second.
        first = []
        disjoint = []
        for value, residual, constant, cancelled in candidates(dict(target), 0):
            best = max(best, value)
            if goal is not None and best > goal:
                return best
            if cancelled is not None and value > box:
                disjoint.append((value - box, cancelled, len(first)))
            first.append((value, residual, constant))
        for _, residual, constant in sorted(first, key=lambda x: -x[0])[:4]:
            for value, _, _, _ in candidates(residual, constant):
                best = max(best, value)
                if goal is not None and best > goal:
                    return best
        # A proportional witness cancels a complete subset of the target.
        # Disjoint subsets replace independent box contributions, so their
        # gains can be added even if more than two witnesses are required.
        # Retain the old search's budget priority; skip packing if exhausted.
        cost = sum(1 + len(w) for _, w, _ in disjoint)
        if len(disjoint) > 2 and self.work + cost <= limit:
            self.work += cost
            gain, _ = pack_disjoint(
                (gain, frozenset(i for i, _ in w), k) for gain, w, k in disjoint
            )
            best = max(best, box + gain)
        return best


    def bounds(self, terms, *, admissible=lambda token: True):
        """Certified lower/upper bounds; None denotes an unattempted side."""
        terms = coeff(terms)
        lo = self._lower_bound(terms, admissible=admissible)
        hi = self._lower_bound(tuple((i, -a) for i, a in terms), admissible=admissible)
        return lo, None if hi is None else -hi

    def implies_lower(self, terms, rhs, *, admissible=lambda token: True):
        # Integral activity permits exact rounding of fractional certificates.
        bound = self.lower_bound(terms, goal=rhs-1, admissible=admissible)
        return bound is not None and bound > rhs-1


def project_equalities(
    rows, internal, *, work_limit=400000, support_cap=128, bits=128, output_cap=16
):
    """Dual row-space projection; return each equation and its certificate."""
    from .engine import Row

    internal = set(internal)
    if not internal:
        return [], dict(work=0, exhausted=False, skipped=0, free=0)
    rows = [r for r in rows if r.eq]
    columns = defaultdict(list)
    active = set()
    meter = Budget(work_limit)
    basis = {}
    skipped = 0
    for k, r in enumerate(rows):
        if not meter.charge(len(r.a)):
            return [], dict(work=meter.work, exhausted=True, skipped=0)
        for i, v in r.a:
            if i in internal:
                columns[i].append((k, v))
                active.add(k)
    if not active:
        return [], dict(work=meter.work, exhausted=False, skipped=0, free=0)

    try:
        for i, c in sorted(columns.items(), key=lambda z: (len(z[1]), z[0])):
            if learn_equality(Row, Row.make(c, 0, 0), basis,
                              support_cap, bits, meter.tick) is None:
                skipped += 1
    except Exhausted:
        return [], dict(work=meter.work, exhausted=True, skipped=skipped)
    # An equation with no internal columns is already in the main engine.
    # Its nullspace vector is just itself; do not spend a projection slot on it.
    free = [i for i in sorted(active) if i not in basis]
    out = []
    seen = set()
    for f in free[:output_cap]:
        weights = {f: Fraction(1)}
        valid = True
        for i, equation in sorted(basis.items(), reverse=True):
            q = equation.a
            if not meter.charge(len(q)):
                return out, dict(work=meter.work, exhausted=True, skipped=skipped, free=len(free))
            v = -sum((weights.get(j, 0) * b for j, b in q[1:]), Fraction(0)) / q[0][1]
            if v:
                if max(v.numerator.bit_length(), v.denominator.bit_length()) > bits:
                    valid = False
                    break
                weights[i] = v
        if not valid:
            continue
        mul = lcm(*(x.denominator for x in weights.values()))
        if mul.bit_length() > bits:
            continue
        lam = {k: int(w * mul) for k, w in weights.items()}
        a = defaultdict(int)
        b = 0
        for k, w in lam.items():
            r = rows[k]
            if not meter.charge(len(r.a)):
                return out, dict(work=meter.work, exhausted=True, skipped=skipped, free=len(free))
            for i, v in r.a:
                a[i] += w * v
            b += w * r.lo
        a = coeff(a)
        # Critical: verify cancellation even if incomplete elimination skipped columns.
        if any(i in internal for i, v in a):
            continue
        r = Row.make(a, b, b)
        if not r.a and r.holds([]):
            continue
        if r not in seen:
            out.append((r, lam))
            seen.add(r)
    return out, dict(work=meter.work, exhausted=False, skipped=skipped, free=len(free))


def prune_affine(entries, keep, history, budget=20000, support=128, bits=256):
    """Only matching ranges and exact equality span of retained rows."""
    from .engine import Row, range_bounds, record_row

    mask = list(keep)
    ranges = {}
    basis = {}
    meter = Budget(budget)
    skips = 0

    def reduce(r):
        if not r.eq or not bounded_equality(r, support, bits):
            return None
        return learn_equality(Row, r, basis, support, bits, meter.tick)

    try:
        for e in history:
            meter.tick(1 + len(e.row.a))
            if e.hard:
                reduce(e.row)
                record_row(ranges, e.row)

        # Labeled/native and direct-order rows are protected by this pass.
        for k, e in enumerate(entries):
            meter.tick(1 + len(e.row.a))
            if mask[k] and e.hard and (e.order or e.label):
                reduce(e.row)
                record_row(ranges, e.row)

        # Only previously retained witnesses can justify removing a row.
        for k, e in enumerate(entries):
            meter.tick(1 + len(e.row.a))
            if not mask[k] or not e.hard or e.order or e.label:
                continue
            r = e.row
            if covers_bounds(*range_bounds(ranges, r.a), r.lo, r.hi):
                mask[k] = False
                skips += 1
                continue
            residual = reduce(r)
            if residual is not None and residual.eq and not residual.a and residual.lo == 0:
                mask[k] = False
                skips += 1
                continue
            record_row(ranges, r)
    except Exhausted:
        pass
    return tuple(mask), dict(
        affine_removed=skips, affine_work=meter.work, affine_budget_exit=int(meter.exhausted)
    )


def prune_inequalities(entries, keep, history, domains, *, budget=20000):
    """Reverse deletion against admissible retained inequality witnesses."""
    mask = list(keep)
    query = WitnessBounds(domains, budget=budget)
    removed = 0

    def finish():
        return tuple(mask), dict(inequality_removed=removed, inequality_work=query.work)

    for batch, prior in ((history, True), (entries, False)):
        for k, e in enumerate(batch):
            if not query.charge(1):
                return finish()
            if not e.hard or (not prior and (not mask[k] or e.label not in ("", "native_deferred_pb"))):
                continue
            if not query.add(e.row, None if prior else k):
                return finish()

    # Each step preserves the conjunction. Removed rows cannot witness deletion.
    for k in range(len(entries)-1, -1, -1):
        if not query.charge(1):
            break
        e = entries[k]
        if not mask[k] or not e.hard or e.order or e.label or len(e.row.a) < 2:
            continue
        if (e.row.lo is None) == (e.row.hi is None):
            continue
        for a, b in sides(e.row):
            if query.implies_lower(a, b, admissible=lambda j: j is None or (j != k and mask[j])):
                mask[k] = False
                removed += 1
    return finish()

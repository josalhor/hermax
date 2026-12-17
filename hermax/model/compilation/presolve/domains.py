"""Exact bounded integer sets: interval, progression, or explicit support."""

from dataclasses import dataclass
from math import gcd
from collections import Counter

from .kernels import (
    Budget,
    Exhausted,
    align_interval,
    linear_congruence,
    isolate,
    covers_bounds,
    residuals,
    ReplayCache,
)


@dataclass(frozen=True, slots=True)
class Domain:
    lo: int
    hi: int
    vals: tuple | None = None
    step: int = 1  # aligned endpoints; residue is implicit in lo

    @staticmethod
    def finite(values):
        a = tuple(sorted(set(values)))
        if not a:
            raise ValueError("empty domain")
        return Domain(a[0], a[-1], a)

    @property
    def residue(self):
        return self.lo % self.step

    @property
    def size(self):
        return (self.hi - self.lo) // self.step + 1 if self.vals is None else len(self.vals)

    def small(self, cap):
        if self.size > cap:
            return None
        return self.vals if self.vals is not None else tuple(range(self.lo, self.hi + 1, self.step))

    def contains(self, x):
        return (
            self.lo <= x <= self.hi
            and (self.step == 1 or (x - self.lo) % self.step == 0)
            and (self.vals is None or x in self.vals)
        )

    def progression(self):
        """Canonical congruence of an explicit support, without losing holes."""
        if self.vals is None:
            return self
        step = 0
        for v in self.vals:
            step = gcd(step, v - self.lo)
            if step == 1:
                break
        step = step or 1
        return self if step == self.step else Domain(self.lo, self.hi, self.vals, step)

    def intersect(self, lo=None, hi=None, vals=None, *, step=1, residue=0):
        """Intersect with a hull, optional finite support and congruence."""
        m = self.step
        if m % step == 0:
            if (self.lo - residue) % step:
                return None
            if vals is None and (lo is None or lo <= self.lo) and (hi is None or hi >= self.hi):
                return self
            r = self.lo % m
        else:
            solution = linear_congruence(m, residue - self.lo, step)
            if solution is None:
                return None
            q, k = solution
            r = self.lo + m * k
            m *= q
        lo = self.lo if lo is None else max(self.lo, lo)
        hi = self.hi if hi is None else min(self.hi, hi)
        if m != 1:
            lo, hi = align_interval(lo, hi, m, r)
        if lo > hi:
            return None
        old = self.vals
        if vals is not None:
            allowed = None if old is None else set(old)
            vals = tuple(
                sorted(
                    {
                        v
                        for v in vals
                        if lo <= v <= hi and (v - lo) % m == 0 and (allowed is None or v in allowed)
                    }
                )
            )
        elif old is not None:
            vals = tuple(v for v in old if lo <= v <= hi and (v - lo) % m == 0)
        if vals is not None:
            if not vals:
                return None
            lo, hi = vals[0], vals[-1]
            if old is None and len(vals) == (hi - lo) // m + 1:
                vals = None
        result = Domain(lo, hi, vals, m if lo != hi else 1)
        return self if result == self else result

    def preimage(self, a, b, lo, hi):
        if not a:
            return self if covers_bounds(b, b, lo, hi) else None
        return self.intersect(
            *isolate(a, None if lo is None else lo - b, None if hi is None else hi - b)
        )

    def small_domain(self, cap=256):
        """Compiler-facing view. Large progressions retain only their hull."""
        if self.step == 1:
            return self
        if self.vals is not None:
            return Domain(self.lo, self.hi, self.vals)
        return Domain.finite(self.small(cap)) if self.size <= cap else Domain(self.lo, self.hi)


class Propagation(Budget):
    """Private, monotone domain state shared by bounded reasoning passes.

    A version tracks both domain and relation refinements. A pass may
    override the update hook to invalidate caches or record provenance.
    """

    def __init__(self, domains, work, progressions):
        super().__init__(work)
        self.d = list(domains)
        self.progressions = progressions
        self.stats = Counter()
        self.version = 0
        self.conflict = False
        self._stable = ReplayCache(4096)

    def visit(self, operation, key, members, *args):
        """Skip only a completed local operation with identical inputs.

        The caller supplies every non-domain dependency in key. Operations
        that stop on a private budget must return False. Changes (including
        tuple/segment changes) invalidate a visit through the shared version.
        Replay logical charges to preserve bounded pass priorities.
        """
        state = tuple(self.d[i] for i in members)
        key = operation.__name__, key
        if self._stable.replay(key, self, lambda old: old == state) is not None:
            self.stats["stable_visits"] += 1
            return
        version, start = self.version, self.work
        if operation(*args) is not False and not self.conflict and version == self.version:
            self._stable.save(key, state, self, start)

    def each(self, operation, items):
        """Stop a pass at the first conflict, not at a local no-op."""
        for item in items:
            operation(item)
            if self.conflict:
                return False
        return True

    def repeat(self, operation):
        """True only when all rounds were spent without reaching stability."""
        for _ in range(self.rounds):
            old = self.version
            operation()
            if self.conflict or old == self.version:
                return False
        return True

    def run_phase(self, operation, *, work=None, rounds=None, prepare=None):
        """One deterministic bounded phase on the existing propagation state."""
        old = self.limit, self.rounds
        self.limit = self.limit if work is None else work
        self.rounds = self.rounds if rounds is None else rounds
        self.work, self.exhausted = 0, False
        try:
            if prepare is not None:
                prepare()
            if not self.conflict and self.repeat(operation):
                self.stats["round_limit"] += 1
        except Exhausted:
            pass
        finally:
            self.limit, self.rounds = old
        return self

    def fail(self, why):
        self.conflict = True

    def set_domain(self, i, lo=None, hi=None, vals=None, why="", *, step=1, residue=0):
        old = self.d[i]
        new = old.intersect(lo, hi, vals, step=step, residue=residue)
        if new is not None and new is not old and self.progressions:
            new = new.progression()
        if new is None:
            self.fail(("domain restriction", i, why))
            return False
        if new is old:
            return False
        self.d[i] = new
        self.version += 1
        self.stats["values_removed"] += old.size - new.size
        self.domain_updated(i, new, why)
        return True

    def domain_updated(self, i, domain, why):
        pass

    def restrict_singleton(self, i, a, lo, hi, why):
        self.set_domain(i, *isolate(a, lo, hi), why=why)

    def propagate_parts(self, row, parts, why, *, charge_sparse=False):
        proposals = residuals(row, parts)
        if proposals is None:
            self.fail((why, row))
            return
        for key, lo, hi in proposals:
            if isinstance(key, tuple):
                if charge_sparse:
                    self.tick(len(self.d[key[0]].vals or ()))
                self.restrict_singleton(*key, lo, hi, (why, row))
            elif key is not None:
                key(lo, hi)
            if self.conflict:
                return

"""Persistent exact cardinality encodings backed by the native card encoder."""

from __future__ import annotations

from dataclasses import dataclass
from numbers import Integral
from typing import Callable, Iterable

import hermax_pycard

from hermax.internal._clause_storage import ClauseStorage


@dataclass(frozen=True)
class ExactTotalizerDelta:
    """New clauses and exact outputs for a threshold request.

    Outputs are signed DIMACS literals or Boolean constants. All fresh IDs
    are in the inclusive interval [first_id, top_id]. Dependencies are the
    positive IDs used by the new clauses that are outside that interval.
    """

    outputs: tuple[int | bool, ...]
    clauses: ClauseStorage
    first_id: int
    top_id: int
    dependencies: tuple[int, ...]


class ExactTotalizerPool:
    """Own a shared encoding namespace for persistent totalizer trees.

    All roots in one pool share a clause history. Append every successful
    delta to the same formula, in request order. Pass the caller's current
    highest allocated variable as top_id when requesting thresholds.
    The pool also remembers its own highest allocated ID and input IDs.
    Its arena is retained until the pool and all its roots are released.
    """

    __slots__ = ("_native", "_busy")

    def __init__(self):
        self._native = hermax_pycard._exact_pool()
        self._busy = False

    def _check_idle(self):
        if self._busy:
            raise RuntimeError("Exact totalizer publication already in progress.")

    def count(self, literals: Iterable[int]) -> ExactTotalizer:
        """Create a root without allocating auxiliary variables or clauses."""
        self._check_idle()
        dims = list(literals)
        if any(isinstance(v, bool) or not isinstance(v, Integral) for v in dims):
            raise TypeError("Exact totalizer inputs must be integer DIMACS literals.")
        dims = [int(v) for v in dims]
        if any(v == 0 for v in dims):
            raise ValueError("Exact totalizer inputs must be nonzero.")
        if any(abs(v) > 2147483647 for v in dims):
            raise OverflowError("Exact totalizer input ID overflow.")
        root = hermax_pycard._exact_root(self._native, dims)
        return ExactTotalizer(self, root, len(dims))


class ExactTotalizer:
    """An immutable sum of literal occurrences with demand-driven exact ranks.

    Create roots through ExactTotalizerPool.count(). Extension and merge
    return new roots in the same pool, retaining all original roots.
    """

    __slots__ = ("_pool", "_root", "_size")

    def __init__(self, pool: ExactTotalizerPool, root: int, size: int):
        self._pool = pool
        self._root = root
        self._size = size

    @property
    def size(self) -> int:
        return self._size

    def extend(self, literals: Iterable[int]) -> ExactTotalizer:
        return self.merge(self._pool.count(literals))

    def merge(self, other: ExactTotalizer) -> ExactTotalizer:
        if not isinstance(other, ExactTotalizer):
            raise TypeError("merge() expects an ExactTotalizer.")
        if other._pool is not self._pool:
            raise ValueError("Exact totalizers must share a pool to merge.")
        self._pool._check_idle()
        root = hermax_pycard._exact_join(self._pool._native, self._root, other._root)
        return ExactTotalizer(self._pool, root, self.size + other.size)

    def thresholds(
        self,
        ranks: Iterable[int],
        *,
        top_id: int = 0,
        publish: Callable[[ExactTotalizerDelta], None] | None = None,
        _verified_exact_one: bool = False,
    ) -> ExactTotalizerDelta:
        """Return exact predicates for count >= each requested rank.

        Only missing ranks and their dependencies are generated. An optional
        publisher receives the packed delta before the native plan commits.
        If publication raises, the ranks remain uncommitted. A publisher that
        has exposed IDs must reserve them even on failure before retrying.
        """
        self._pool._check_idle()
        ranks = tuple(ranks)
        if any(isinstance(k, bool) or not isinstance(k, Integral) for k in ranks):
            raise TypeError("Exact totalizer ranks must be integers.")
        if isinstance(top_id, bool) or not isinstance(top_id, Integral):
            raise TypeError("top_id must be an integer.")
        if top_id < 0:
            raise ValueError("top_id must be nonnegative.")
        self._pool._busy = True
        try:
            requested = [int(k) for k in ranks if 1 <= k <= self.size]
            args = (self._pool._native, self._root, requested, int(top_id))
            if _verified_exact_one:
                args += (True,)
            plan, outputs, clauses, first, top, deps = hermax_pycard._exact_prepare(*args)
            values = iter(outputs)
            delta = ExactTotalizerDelta(
                tuple(True if k <= 0 else False if k > self.size else next(values) for k in ranks),
                ClauseStorage._wrap(clauses),
                first,
                top,
                deps,
            )
            if publish is not None:
                publish(delta)
            hermax_pycard._exact_commit(plan)
            return delta
        finally:
            self._pool._busy = False

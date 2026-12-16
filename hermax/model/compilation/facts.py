"""Model-scoped permanent facts, not an inference engine.

Preserve the existing shared StructureFacts contract for PB-local projections.
Only the hard-posting caller can establish Abs and ladder-order facts.
"""

from hermax.internal.operation_cache import _Identity
from hermax.internal.structure_facts import StructureFacts
from .presolve.kernels import order_implied, record_order


class ModelFacts(StructureFacts):
    def __init__(self):
        super().__init__()
        self._abs_upper = {}
        self._ladder_orders = {}
        self._arithmetic = None
        # A capped prefix index of actual posted hard units. It is not a
        # propagation engine; no scanning or revisiting earlier clauses.
        self.hard_units = set()

    def record_hard_unit(self, dim):
        if len(self.hard_units) < 8192:
            self.hard_units.add(dim)

    def abs_upper(self, source, default):
        return self._abs_upper.get(_Identity(source), default)

    def record_abs_upper(self, source, limit):
        key = _Identity(source)
        self._abs_upper[key] = min(limit, self._abs_upper.get(key, limit))

    def implies_ladder_order(self, left, right, offset):
        return order_implied(self._ladder_orders, _Identity(left), _Identity(right), offset)

    def record_ladder_order(self, left, right, offset):
        record_order(self._ladder_orders, _Identity(left), _Identity(right), offset)

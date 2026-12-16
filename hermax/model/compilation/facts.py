"""Model-scoped permanent facts, not an inference engine.

Preserve the existing shared StructureFacts contract for PB-local projections.
Only the hard-posting caller can establish Abs and ladder-order facts.
"""

from hermax.internal.operation_cache import _Identity
from hermax.internal.structure_facts import StructureFacts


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
        source, target = _Identity(left), _Identity(right)
        neighbors = self._ladder_orders.get(source)
        if neighbors:
            direct = neighbors.get(target)
            if direct is not None and direct >= offset:
                return True
            # Keep the existing deterministic insertion order and budget.
            for i, (middle, first) in enumerate(neighbors.items()):
                if i == 8:
                    break
                tail = self._ladder_orders.get(middle)
                second = tail.get(target) if tail is not None else None
                if second is not None and first + second >= offset:
                    return True
        return False

    def record_ladder_order(self, left, right, offset):
        source, target = _Identity(left), _Identity(right)
        neighbors = self._ladder_orders.setdefault(source, {})
        neighbors[target] = max(offset, neighbors.get(target, offset))

"""Native enforcement of a planned semantic batch."""

from .planner import Policy, Entry, Row, Domain, edge
from .ladder import Ladder, order_rows
from .session import Session
from .kernels import order_mask


class NativeEmitter:
    def __init__(self, facts=None, policy=Policy()):
        self.session = Session(facts, policy)
        self.owners = {}
        self.objects = {}
        self.ladders = {}
        self.last = None
        self.emitting = False

    @property
    def active(self):
        return self.emitting

    def check(self):
        self.session.check()

    @staticmethod
    def bindings():
        from ...expressions import PBConstraint, ClauseGroup
        from ...variables import IntVar
        from ...integer.thresholds import ThresholdLiterals
        from ..semantic_compare import hard_ladder_order

        return PBConstraint, ClauseGroup, IntVar, ThresholdLiterals, hard_ladder_order

    def _atom(self, key, obj, d):
        if key in self.owners:
            return self.owners[key]
        i = self.session.facts.atom(d)
        self.owners[key] = i
        self.objects[i] = obj
        return i

    def _baseline_mask(self, model, identity=None):
        """Replicate native first-eight two-hop policy without modifying it."""
        if identity is None:
            from hermax.internal.operation_cache import _Identity as identity
        def native(entry):
            if entry.order:
                u, v, w = edge(entry.row)
                return identity(self.objects[v]), identity(self.objects[u]), -w

        return order_mask(model._structure_facts._ladder_orders,
                          (native(e) for e, _ in self.session.pending))

    def _compact_payloads(self, model, plan, payloads, bindings):
        return payloads

    def _post_payload(self, model, entry, payload, bindings):
        model._post_hard_now(payload)

    def flush(self, model, *, route=True, bindings=None, identity=None, exact_one_groups=(), guarded_rows=(), pending_distinct=()):
        self.check()
        if self.active:
            return
        if not self.session.pending:
            model._deferred_pb.commit(model, route=route)
            return
        PBConstraint, ClauseGroup, IntVar, ThresholdLiterals, hard_order = (
            bindings or self.bindings()
        )
        hard0, soft0 = len(model._hard), len(model._soft_store.rows)

        def raw(rows):
            # Keep existing ClauseGroup realization and posting bookkeeping.
            group = ClauseGroup._from_dimacs_trusted(model, rows)
            model._post_hard_now(group)

        def emit(plan, payloads):
            self.emitting = True
            try:
                if plan.conflict:
                    raw(((),))
                else:
                    self._select_integer_encodings(model, plan)
                    payloads = self._compact_payloads(model, plan, payloads, bindings)
                    for i, d in sorted(plan.clipped.items()):
                        raw(tuple(self.ladders[i].bounds(d)))
                    for take, e, c in zip(plan.keep, plan.entries, payloads):
                        if c is None:
                            continue
                        if not take:
                            if not e.order:
                                self._realize_dropped(
                                    model,
                                    c,
                                    (
                                        PBConstraint,
                                        ClauseGroup,
                                        IntVar,
                                        ThresholdLiterals,
                                        hard_order,
                                    ),
                                )
                            continue
                        if e.order and plan.clipped:
                            raw(order_rows(e.row, self.ladders, plan.clipped))
                        else:
                            self._post_payload(model, e, c, (
                                PBConstraint, ClauseGroup, IntVar, ThresholdLiterals, hard_order,
                            ))
                # Existing normalized PB queue retains sorting, structural fact
                # handling, and encoding caches. It must commit before publishing
                # semantic facts, even if a retained row entered that queue.
                model._deferred_pb.commit(model, route=False)
                if not plan.conflict:
                    # Publishing original orders is sound even if reduced: all
                    # witnesses now exist. No self-use during lowering.
                    for e in plan.entries:
                        if e.order and e.hard:
                            u, v, w = edge(e.row)
                            model._structure_facts.record_ladder_order(
                                self.objects[v], self.objects[u], -w
                            )
            finally:
                self.emitting = False

        plan = self.session.flush(
            emit,
            baseline_mask=self._baseline_mask(model, identity),
            exact_one_groups=exact_one_groups,
            guarded_rows=guarded_rows,
            pending_distinct=pending_distinct,
        )
        self.last = plan.stats
        # Routing happens once, after all clauses exist. If backend routing fails,
        # caller must use the existing recovery path; never replay emitted rows.
        if route:
            try:
                model._inc_state.route_deltas(hard0, soft0)
            except BaseException:
                self.session.poisoned = True
                raise
        return plan

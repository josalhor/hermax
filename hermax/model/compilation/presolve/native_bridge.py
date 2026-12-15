"""Integration adapter for Hermax's Model/DeferredPB contract.

Install this package at hermax/model/compilation/presolve. This file is also
importable standalone for mock integration tests. Native APIs are passed as
explicit bindings (no import or SAT allocation while analyzing a batch).
"""

from .planner import Policy, Entry, Row, Domain, edge
from .ladder import Ladder, order_rows
from .session import Session
from itertools import islice, chain


class NativeSemantic:
    def __init__(self, facts=None, policy=Policy(), *, enabled=False):
        self.enabled = enabled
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

    def capture(self, model, c, bindings=None):
        self.check()
        if not self.enabled or self.active:
            return False
        PBConstraint, ClauseGroup, IntVar, ThresholdLiterals, hard_order = (
            bindings or self.bindings()
        )
        if (
            not isinstance(c, PBConstraint)
            or c._conditions
            or getattr(c, "_compiled", None) is not None
        ):
            return False
        lhs, rhs, op = c._lhs, c._rhs, c._op
        # First integration scope: explicit affine hard comparisons containing
        # plain semantic integer operands. Boolean-only PB, lazy nonlinear
        # expressions, guarded, reified, raw clauses and objectives keep their
        # exact old pipeline. Validation remains at the original posting boundary.
        if op not in ("<=", "<", ">=", ">", "==") or not (lhs.int_terms or rhs.int_terms):
            return False
        terms = []
        constant = 0
        for side, sgn in ((lhs, 1), (rhs, -1)):
            if type(side.constant) is not int:
                return False
            constant += sgn * side.constant
            for a, x in side.int_terms:
                if type(a) is not int or type(x) is not IntVar or x._is_view:
                    return False
                if x._model is not model:
                    raise ValueError("foreign integer owner")
                terms.append(("int", x, sgn * a))
            for t in side.terms:
                a, literal = t.coefficient, t.literal
                if type(a) is not int:
                    return False
                if literal._model is not model:
                    raise ValueError("foreign literal")
                a *= sgn
                if not literal.polarity:
                    constant += a
                    a = -a
                terms.append(("bool", literal, a))
        # All checks before registering any atoms. Boolean aliases to order cuts
        # are abstracted as independent atoms: weaker, sound outer approximation.
        # No raw Boolean or integer bound is emitted unless a primary order
        # endpoint has a validated contiguous ID range.
        owner_terms = []
        for kind, x, a in terms:
            if not a:
                continue
            if kind == "int":
                i = self._atom(("int", id(x)), x, Domain(x.lb, x.ub))
                bits = x._threshold_lits
                if not x._binary_primary and (x.lb == x.ub or isinstance(bits, ThresholdLiterals)):
                    if x.lb < x.ub and len(bits) != x.ub - x.lb:
                        raise RuntimeError("unexpected ladder shape")
                    self.ladders[i] = Ladder(x.lb, x.ub, 0 if x.lb == x.ub else bits.start)
            else:
                i = self._atom(("bool", x.id), x, Domain(0, 1))
            owner_terms.append((i, a))
        target = -constant
        lo = target + int(op == ">") if op in (">=", ">", "==") else None
        hi = target - int(op == "<") if op in ("<=", "<", "==") else None
        r = Row.make(owner_terms, lo, hi)
        h = hard_order(c)
        order = h is not None and edge(r) is not None and all(i in self.ladders for i, _ in r.a)
        if order:
            u, v, w = edge(r)
            left, right, offset = h
            # Fail closed if a future branch changes the sign/owner convention.
            if self.objects[v] is not left or self.objects[u] is not right or w != -offset:
                return False
        self.session.eager = bool(model._auto_commit_pb)
        self.session.post(Entry(r, order=order), c)
        return True

    def observe_unit(self, model, c, bindings=None, literal_type=None):
        """Observe only a successfully posted raw hard Literal. No SAT inference.
        IntVar order thresholds already have exact semantics and stable ownership.
        Binary thresholds and opaque equality indicators remain untouched.
        """
        if not self.enabled or self.active:
            return
        if literal_type is None:
            from ...expressions import Literal as literal_type
        if not isinstance(c, literal_type):
            return
        _, _, IntVar, ThresholdLiterals, _ = bindings or self.bindings()
        dim = model._lit_to_dimacs(c)
        i = self.owners.get(("bool", abs(dim)))
        if i is not None:
            self.session.facts.record_bound(i, lo=int(dim > 0), hi=int(dim > 0))
        owned = model._intvar_threshold_owner_by_litid.get(abs(dim))
        if owned is None:
            return
        x, offset = owned
        if type(x) is not IntVar or x._is_view or x._binary_primary:
            return
        bits = x._threshold_lits
        if (
            not isinstance(bits, ThresholdLiterals)
            or not 0 <= offset < len(bits)
            or bits.start + offset != abs(dim)
        ):
            return
        i = self._atom(("int", id(x)), x, Domain(x.lb, x.ub))
        self.ladders[i] = Ladder(x.lb, x.ub, bits.start)
        k = x.lb + offset + 1
        self.session.facts.record_bound(i, lo=k if dim > 0 else None, hi=k - 1 if dim < 0 else None)

    def _baseline_mask(self, model, identity=None):
        """Replicate native first-eight two-hop policy without modifying it."""
        if identity is None:
            from hermax.internal.operation_cache import _Identity as identity
        original = model._structure_facts._ladder_orders
        changes = {}
        mask = []

        def val(s, t):
            v = original.get(s, {}).get(t)
            w = changes.get(s, {}).get(t)
            if v is None:
                return w
            if w is None:
                return v
            return max(v, w)

        for e, _ in self.session.pending:
            if not e.order:
                mask.append(True)
                continue
            u, v, w = edge(e.row)
            s, t = identity(self.objects[v]), identity(self.objects[u])
            off = -w
            a = original.get(s, {})
            b = changes.get(s, {})
            q = val(s, t)
            implied = q is not None and q >= off
            if not implied:
                for middle in islice(chain(a, (j for j in b if j not in a)), 8):
                    tail = val(middle, t)
                    if tail is not None and val(s, middle) + tail >= off:
                        implied = True
                        break
            mask.append(not implied)
            if not implied:
                changes.setdefault(s, {})[t] = off if q is None else max(q, off)
        return tuple(mask)

    def flush(self, model, *, route=True, bindings=None, identity=None, v4_eos=(), v4_guarded=()):
        self.check()
        if self.active:
            return
        if not self.enabled or not self.session.pending:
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
                    for i, d in sorted(plan.clipped.items()):
                        raw(tuple(self.ladders[i].bounds(d)))
                    rewrites, supports = ({}, ())
                    if hasattr(self, "_prepare_rewrites"):
                        rewrites, supports = self._prepare_rewrites(
                            model,
                            plan,
                            payloads,
                            (PBConstraint, ClauseGroup, IntVar, ThresholdLiterals, hard_order),
                        )
                        if supports:
                            raw(supports)
                    for idx, (take, e, c) in enumerate(zip(plan.keep, plan.entries, payloads)):
                        if c is None:
                            continue
                        if not take:
                            if hasattr(self, "_realize_dropped") and not e.order:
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
                        if idx in rewrites:
                            self._emit_rewrite(model, rewrites[idx])
                        elif e.order and plan.clipped:
                            raw(order_rows(e.row, self.ladders, plan.clipped))
                        else:
                            model._post_hard_now(c)
                # Existing normalized PB queue retains sorting, structural fact
                # handling, and encoding caches. It must commit before publishing
                # semantic facts, even if a retained row entered that queue.
                model._deferred_pb.commit(model, route=False)
                if hasattr(self, "_simplify_suffix"):
                    self._simplify_suffix(model, plan, hard0)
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
            v4_eos=v4_eos,
            v4_guarded=v4_guarded,
        )
        self.last = plan.stats
        if hasattr(self, "_next_domain_units"):
            self.domain_units.update(self._next_domain_units)
            del self._next_domain_units
        # Routing happens once, after all clauses exist. If backend routing fails,
        # caller must use the existing recovery path; never replay emitted rows.
        if route:
            try:
                model._inc_state.route_deltas(hard0, soft0)
            except BaseException:
                self.session.poisoned = True
                raise
        return plan

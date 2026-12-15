"""Experimental extension of the existing native bridge.

No new SAT encoder: exact registered representations are interpreted for analysis;
optional domain cofactors feed a smaller PBConstraint to the original dispatcher.
The latter is NOT guaranteed to reduce native CNF: require matched native gates.
"""

from collections import defaultdict, Counter
from .native_bridge import NativeSemantic, Entry, Row, Domain, edge, Ladder
from .semantic import (
    Representations,
    Predicate,
    compact_function,
    forbidden_runs,
    binary_forbid_interval,
    order_forbid_interval,
)


class ExtendedSemantic(NativeSemantic):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.representations = Representations(self.session.facts)
        self.pred_meta = {}
        self.families = defaultdict(dict)
        self.integer_ids = set()
        self.bool_ids = {}
        self.coverage = Counter()
        self.domain_units = {}
        self._rewrite_stats = Counter()
        self.dirty_families = set()
        self.binary_bits = {}
        self.v4_guarded_rows = []
        self._v4_guarded_seen = set()

    def register_predicate(self, x, kind, value, dim):
        # Called at the exact definition producer, not at arbitrary model use.
        if not self.enabled or x._is_view:
            return
        self.pred_meta.setdefault((int(dim), kind), (x, int(value)))

    def _integer(self, x, ThresholdLiterals):
        existing = self.owners.get(("int", id(x)))
        if existing is not None:
            return existing
        i = self._atom(("int", id(x)), x, Domain(x.lb, x.ub))
        self.integer_ids.add(i)
        bits = x._threshold_lits
        if x._binary_primary:
            for j, bit in enumerate(x._binary_view):
                self.binary_bits[bit] = (i, j)
        if not x._binary_primary and (x.lb == x.ub or isinstance(bits, ThresholdLiterals)):
            if x.lb < x.ub and len(bits) != x.ub - x.lb:
                raise RuntimeError("unexpected ladder shape")
            self.ladders[i] = Ladder(x.lb, x.ub, 0 if x.lb == x.ub else bits.start)
        return i

    def _bool(self, dim, obj=None):
        i = self._atom(("bool", abs(dim)), obj, Domain(0, 1))
        self.bool_ids[i] = abs(dim)
        return i

    def _pred(self, m, dim, IntVar, ThresholdLiterals, *, prefer_eq=True):
        # Signed equality endpoints may alias a negative threshold. Check both signs.
        eqmap = getattr(m, "_intvar_eq_owner_by_litid", {})
        for kind in ("eq", "ge") if prefer_eq else ("ge", "eq"):
            for sd in (dim, -dim):
                got = self.pred_meta.get((sd, kind))
                if got is None and kind == "eq":
                    got = eqmap.get(sd)
                if got is None and kind == "ge" and sd > 0:
                    o = m._intvar_threshold_owner_by_litid.get(sd)
                    if o is not None:
                        x, k = o
                        if type(x) is IntVar and not x._is_view and not x._binary_primary:
                            ts = x._threshold_lits
                            if (
                                isinstance(ts, ThresholdLiterals)
                                and 0 <= k < len(ts)
                                and ts.start + k == sd
                            ):
                                got = (x, x.lb + k + 1)
                if got is None:
                    continue
                x, k = got
                if type(x) is not IntVar or x._is_view or x._model is not m:
                    continue
                if self.active and ("int", id(x)) not in self.owners:
                    continue
                i = self._integer(x, ThresholdLiterals)
                p = Predicate(i, kind, k, sd)
                self.representations.predicate(p)
                return p, 1 if dim == sd else -1
        return None

    def _terms(self, m, c, IntVar, *, allow_conditions=False):
        # Preserve the existing operand validation boundary. Only immutable plain
        # integer and Boolean terms are accepted. Views/nonlinear objects stay old.
        if (c._conditions and not allow_conditions) or getattr(c, "_compiled", None) is not None:
            return None
        if c._op not in ("<=", "<", ">=", ">", "=="):
            return None
        bt = []
        it = []
        constant = 0
        for side, sgn in ((c._lhs, 1), (c._rhs, -1)):
            if type(side.constant) is not int:
                return None
            constant += sgn * side.constant
            for a, x in side.int_terms:
                if type(a) is not int or type(x) is not IntVar or x._is_view:
                    return None
                if x._model is not m:
                    raise ValueError("foreign integer owner")
                if a:
                    it.append((sgn * a, x))
            for t in side.terms:
                if type(t.coefficient) is not int:
                    return None
                if t.literal._model is not m:
                    raise ValueError("foreign literal")
                if t.coefficient:
                    bt.append((sgn * t.coefficient, m._lit_to_dimacs(t.literal)))
        return bt, it, constant

    def _row(self, m, bt, it, c, op, IntVar, ThresholdLiterals):
        groups = defaultdict(list)
        a = []
        linear = defaultdict(int)
        owner_count = 0
        for w, x in it:
            linear[self._integer(x, ThresholdLiterals)] += w
        for w, dim in bt:
            pinfo = self._pred(m, dim, IntVar, ThresholdLiterals)
            if pinfo is None:
                i = self._bool(dim)
                if dim < 0:
                    c += w
                    w = -w
                a.append((i, w))
                continue
            p, s = pinfo
            owner_count += 1
            if s < 0:
                c += w
                w = -w
            groups[p.owner].append((w, p))
        for i, terms in groups.items():
            # Keep lone equality indicators explicit; across multiple rows this
            # exposes conservation identities. Group other exact unary functions.
            if len(terms) == 1 and terms[0][1].kind == "eq":
                w, p = terms[0]
                b = self._bool(p.dim)
                sign = 1 if p.dim > 0 else -1
                if sign < 0:
                    c += w
                    w = -w
                a.append((b, w))
                if self.families[i].get(p.value) != (b, sign):
                    self.families[i][p.value] = (b, sign)
                    self.dirty_families.add(i)
                d = self.session.facts.domains[i]
                v = 0 if not d.contains(p.value) else (1 if d.lo == d.hi == p.value else None)
                if v is not None:
                    fixed = v if sign > 0 else 1 - v
                    self.session.facts.record_bound(b, lo=fixed, hi=fixed)
                continue
            result = self.representations.function(i, terms, linear.get(i, 0))
            if result is not None:
                v, w, base = result
                c += base
                if v is not None and w:
                    a.append((v, w))
                linear.pop(i, None)
                continue
            # Cap exit: retain independent literal atoms, a sound relaxation.
            for w, p in terms:
                b = self._bool(p.dim)
                if p.dim < 0:
                    c += w
                    w = -w
                a.append((b, w))
        a.extend((i, w) for i, w in linear.items() if w)
        lo = -c + int(op == ">") if op in (">=", ">", "==") else None
        hi = -c - int(op == "<") if op in ("<=", "<", "==") else None
        return Row.make(a, lo, hi), owner_count

    def capture(self, m, c, bindings=None):
        self.check()
        if not self.enabled or self.active:
            return False
        PBConstraint, _, IntVar, ThresholdLiterals, hard_order = bindings or self.bindings()
        if not isinstance(c, PBConstraint):
            return False
        t = self._terms(m, c, IntVar)
        if t is None:
            return False
        bt, it, constant = t
        # Do not intercept ordinary Boolean PBs: existing queue + structure facts
        # keep their current sorting, normalization and early registration.
        if not it and not any(
            self._pred(m, d, IntVar, ThresholdLiterals) is not None for _, d in bt
        ):
            return False
        r, _ = self._row(m, bt, it, constant, c._op, IntVar, ThresholdLiterals)
        h = hard_order(c)
        order = h is not None and edge(r) is not None and all(i in self.ladders for i, _ in r.a)
        if order:
            u, v, w = edge(r)
            left, right, offset = h
            if self.objects[v] is not left or self.objects[u] is not right or w != -offset:
                return False
        self.session.eager = bool(m._auto_commit_pb)
        self.session.post(Entry(r, order=order), c)
        self.coverage["semantic_postings"] += 1
        return True

    def _record_domain(self, i, new):
        f = self.session.facts
        d = f.domains[i]
        if new is None:
            f.inconsistent = True
            f.epoch += 1
            return
        vals = d.small(self.representations.cap)
        if vals is not None:
            vs = tuple(v for v in vals if new.contains(v))
            if not vs:
                f.inconsistent = True
                f.epoch += 1
                return
            nd = Domain.finite(vs)
            if nd != d:
                f.domains[i] = nd
                f.epoch += 1
        else:
            f.record_bound(i, new.lo, new.hi)

    def observe_unit(self, m, c, bindings=None, literal_type=None):
        if not self.enabled or self.active:
            return
        if literal_type is None:
            from ...expressions import Literal as literal_type
        if not isinstance(c, literal_type):
            return
        _, _, IntVar, ThresholdLiterals, _ = bindings or self.bindings()
        d = m._lit_to_dimacs(c)
        i = self._bool(d)
        self.session.facts.record_bound(i, lo=int(d > 0), hi=int(d > 0))
        z = self._pred(m, d, IntVar, ThresholdLiterals)
        if z is None:
            return
        p, s = z
        f = self.session.facts
        dom = f.domains[p.owner]
        if p.kind == "ge":
            f.record_bound(
                p.owner, lo=p.value if s > 0 else None, hi=p.value - 1 if s < 0 else None
            )
        elif s > 0:
            f.record_bound(p.owner, lo=p.value, hi=p.value)
        else:
            vals = dom.small(self.representations.cap)
            if vals is not None:
                keep = [x for x in vals if x != p.value]
                self._record_domain(p.owner, Domain.finite(keep) if keep else None)

    def observe_post(self, m, c, bindings=None, relation_type=None, distinct_type=None):
        if not self.enabled or self.active:
            return
        if distinct_type is None:
            from .native_metadata import SemanticDistinct as distinct_type
        PBConstraint, _, IntVar, ThresholdLiterals, _ = bindings or self.bindings()
        if (
            self.session.policy.v4
            and isinstance(c, PBConstraint)
            and len(c._conditions) == 1
            and c._op == "=="
        ):
            terms = self._terms(m, c, IntVar, allow_conditions=True)
            if terms is not None:
                bt, it, constant = terms
                if not bt and len(it) == 2:
                    row, _ = self._row(m, bt, it, constant, c._op, IntVar, ThresholdLiterals)
                    if row.eq and len(row.a) == 2:
                        dim = m._lit_to_dimacs(c._conditions[0])
                        item = (((self._bool(dim), int(dim > 0)),), row)
                        if item not in self._v4_guarded_seen:
                            self._v4_guarded_seen.add(item)
                            self.v4_guarded_rows.append(item)
        # IntRelation exposes mutable public metadata: never infer from it.
        # Only the producer-tagged, unmodified positive distinct group is trusted.
        if (
            type(c) is distinct_type
            and c._negative is not None
            and (not hasattr(c, "_arithmetic_valid") or c._arithmetic_valid())
        ):
            xs = c._arithmetic_items
            if all(type(x) is IntVar and not x._is_view and x._model is m for x in xs):
                self.session.facts.record_distinct(self._integer(x, ThresholdLiterals) for x in xs)
                self.coverage["committed_distinct"] += 1

    def _shadow_pending(self, m, bindings):
        _, _, IntVar, ThresholdLiterals, _ = bindings
        # Read the normalized queue, do not emit or reorder it. Only permanent
        # unguarded hard entries; a soft PB has a relaxation guard.
        out = []
        terms = 0
        for e in getattr(m._deferred_pb, "pending", ()):
            c = e.constraint
            if c.conditions:
                continue
            ls, ws, op, b = c.comparison.for_batch()
            terms += len(ls) + 1
            if terms > self.session.policy.max_terms:
                break
            if (
                op not in ("<=", ">=", "==")
                or type(b) is not int
                or any(type(w) is not int for w in ws)
            ):
                continue
            r, _ = self._row(
                m,
                [(w, m._lit_to_dimacs(literal)) for literal, w in zip(ls, ws)],
                [],
                -b,
                op,
                IntVar,
                ThresholdLiterals,
            )
            out.append((Entry(r, label="native_deferred_pb"), None))
        self.coverage["shadow_pb_rows"] += len(out)
        return out

    def flush(self, m, *, route=True, bindings=None, identity=None):
        self.check()
        if self.active:
            return
        if not self.enabled:
            return super().flush(m, route=route, bindings=bindings, identity=identity)
        b = bindings or self.bindings()
        n = len(self.session.pending)
        self.session.eager = bool(m._auto_commit_pb)
        try:
            self.session.pending.extend(self._shadow_pending(m, b))
            # Every predicate here was supplied by an existing exact definition.
            # Complete families yield two algebraic facts; incomplete ones do not.
            for i in sorted(self.dirty_families):
                self.representations.partition(i, self.families[i])
            self.dirty_families.clear()
            eos = ()
            guarded = ()
            if self.session.policy.v4:
                eos = tuple(
                    tuple((self._bool(dim), int(dim > 0)) for dim in group)
                    for group in m._structure_facts.eo.groups
                    if len(group) >= 2
                )
                from .v4 import Guarded

                guarded = tuple(Guarded(guards, row) for guards, row in self.v4_guarded_rows)
            p = super().flush(
                m,
                route=route,
                bindings=b,
                identity=identity,
                v4_eos=eos,
                v4_guarded=guarded,
            )
        except BaseException:
            if not self.session.poisoned:
                del self.session.pending[n:]
            raise
        finally:
            self.representations.reset_budget()
        if p is not None:
            self.last.update(self._rewrite_stats)
            self._rewrite_stats.clear()
        return p

    def _support_rows(self, i, d):
        f = self.session.facts
        declared = f.declared[i]
        if i in self.integer_ids:
            x = self.objects[i]
            for lo, hi in forbidden_runs(declared, d):
                if i in self.ladders:
                    yield order_forbid_interval(self.ladders[i], lo, hi)
                elif x._binary_primary:
                    yield from binary_forbid_interval(x._binary_view, x.lb, lo, hi)
                else:
                    raise ValueError("unsupported representation")
        elif i in self.bool_ids and d.lo == d.hi:
            bit = self.bool_ids[i]
            yield (bit if d.lo else -bit,)
        else:
            raise ValueError("no concrete support representation")

    def _prepare_rewrites(self, m, plan, payloads, bindings):
        """Optional cofactor stage. All facts used are explicitly enforced by
        support clauses BEFORE replacing any row; otherwise original row stays.
        The term-count gate is a heuristic, not a native CNF dominance proof.
        """
        if not self.session.policy.rewrite_domains or plan.conflict:
            return {}, ()
        _, _, IntVar, ThresholdLiterals, _ = bindings
        f = self.session.facts
        changed = {}
        supports = {}
        saved = 0
        charged = 0
        proposals = []

        # Existing facts may have been derived in an earlier batch without CNF units.
        def effective(i):
            return plan.narrowed.get(i, f.domains[i])

        for idx, (take, e, c) in enumerate(zip(plan.keep, plan.entries, payloads)):
            if not take or e.order or c is None:
                continue
            t = self._terms(m, c, IntVar)
            if t is None:
                continue
            bt, it, const = t
            new = []
            newit = []
            groups = defaultdict(list)
            used = set()
            work = 0
            for w, dim in bt:
                info = self._pred(m, dim, IntVar, ThresholdLiterals)
                if info is not None:
                    groups[info[0].owner].append((w, dim, info))
                    continue
                i = self.owners.get(("bool", abs(dim)))
                d = effective(i) if i is not None else Domain(0, 1)
                if i is not None and d.lo == d.hi:
                    const += w * int(d.lo == (dim > 0))
                    used.add(i)
                else:
                    new.append((w, dim))
            for w, x in it:
                i = self.owners.get(("int", id(x)))
                d = effective(i) if i is not None else Domain(x.lb, x.ub)
                if i is not None and d.lo == d.hi:
                    const += w * d.lo
                    used.add(i)
                else:
                    newit.append((w, x))
            for i, items in groups.items():
                d = effective(i)
                values = d.small(self.representations.cap)
                if values is None or d == f.declared[i]:
                    new.extend((w, dim) for w, dim, _ in items)
                    continue
                work += len(values) * len(items)
                if work > self.session.policy.max_terms:
                    new.extend((w, dim) for w, dim, _ in items)
                    continue
                # Compute on the signed exact predicate, not its raw variable.
                local = 0
                pts = []
                for w, dim, (p, s) in items:
                    if s < 0:
                        local += w
                        w = -w
                    pts.append((w, p))
                compact = compact_function(values, pts)
                if compact is not None and len(compact[1]) < len(items):
                    const += local + compact[0]
                    new.extend(compact[1])
                    used.add(i)
                    continue
                for w, dim, (p, s) in items:
                    vals = {p.value_at(x) if s > 0 else 1 - p.value_at(x) for x in values}
                    if len(vals) == 1:
                        const += w * next(iter(vals))
                        used.add(i)
                    else:
                        new.append((w, dim))
            oldn = len(bt) + len(it)
            newn = len(new) + len(newit)
            if newn >= oldn:
                continue
            local = {}
            try:
                for i in used:
                    d = effective(i)
                    if self.domain_units.get(i) == d:
                        continue
                    rows = tuple(self._support_rows(i, d))
                    local[i] = (d, rows)
            except ValueError:
                continue
            proposals.append(
                (idx, oldn - newn, local, (new, newit, const, c._op, tuple(d for _, d in bt)))
            )
        # Shared domain premises are paid once per batch. Do not penalize the
        # first small row for restrictions used by many subsequent rows.
        pooled = {i: v for _, _, local, _ in proposals for i, v in local.items()}
        pooled_cost = sum(len(r) for _, rs in pooled.values() for r in rs)
        pooled_saved = sum(n for _, n, _, _ in proposals)
        if pooled_saved > pooled_cost:
            supports = pooled
            saved = pooled_saved
            charged = pooled_cost
            changed = {idx: recipe for idx, _, _, recipe in proposals}
        else:
            for idx, n, local, recipe in proposals:
                fresh = {i: v for i, v in local.items() if i not in supports}
                cost = sum(len(r) for _, rs in fresh.values() for r in rs)
                if n <= cost:
                    continue
                supports.update(fresh)
                saved += n
                charged += cost
                changed[idx] = recipe
        if not changed:
            return {}, ()
        self._rewrite_stats.update(
            {
                "cofactor_rows": len(changed),
                "cofactor_terms_saved": saved,
                "cofactor_support_literals": charged,
            }
        )
        self._next_domain_units = {i: d for i, (d, _) in supports.items()}
        return changed, tuple(r for _, rs in supports.values() for r in rs)

    def _realize_dropped(self, m, c, bindings):
        _, _, IntVar, _, _ = bindings
        t = self._terms(m, c, IntVar)
        if t is not None and t[0]:
            m._ensure_deferred_defs_in_group((tuple(d for _, d in t[0]),))

    def _emit_rewrite(self, m, recipe):
        from ...expressions import PBExpr, PBConstraint, Term

        bt, it, c, op, old = recipe
        # Preserve public exact predicate definitions even for removed terms.
        m._ensure_deferred_defs_in_group((old,))
        lhs = PBExpr(m, [Term(w, m._dimacs_to_lit(d)) for w, d in bt], c, int_terms=it)
        m._post_hard_now(PBConstraint(m, lhs, op, PBExpr.from_item(0)))

    def _simplify_suffix(self, m, plan, hard0):
        if not self.session.policy.simplify_suffix or plan.conflict:
            return
        from .suffix import simplify_suffix, bit_fixed

        f = self.session.facts

        def eff(i):
            return plan.narrowed.get(i, f.domains[i])

        # Bounded by actual new clause stream, not the size of declared domains.
        work = 0
        dims = set()
        rows = []
        for k in range(hard0, len(m._hard)):
            r = tuple(m._hard[k])
            work += len(r) + 1
            if work > self.session.policy.max_terms * 5:
                self._rewrite_stats["suffix_budget_exit"] += 1
                return
            rows.append(r)
            dims.update(map(abs, r))
        fixed = {}
        conflicting = set()

        def add(bit, v):
            if bit not in dims or v is None or bit in conflicting:
                return
            if bit in fixed and fixed[bit] != bool(v):
                conflicting.add(bit)
                fixed.pop(bit, None)
                return
            fixed[bit] = bool(v)

        # Only query literals actually appearing in the newly emitted suffix.
        # Private deferred predicates need their exact definitions realized first.
        realized = getattr(m, "_realized_literal_defs", ())
        pending = getattr(m, "_pending_literal_defs", {})
        owner_map = m._intvar_threshold_owner_by_litid
        for dim in dims:
            i = self.owners.get(("bool", dim))
            if (
                i is not None
                and (dim not in pending or dim in realized)
                and (
                    dim in realized
                    or not any(sd in self.representations.predicates for sd in (dim, -dim))
                )
            ):
                d = eff(i)
                if d.lo == d.hi:
                    add(dim, d.lo)
            owned = owner_map.get(dim)
            if owned is not None:
                x, k = owned
                i = self.owners.get(("int", id(x)))
                if i is not None and i in self.ladders:
                    L = self.ladders[i]
                    if 0 <= k < L.ub - L.lb and L.start + k == dim:
                        t = L.lb + k + 1
                        d = eff(i)
                        if d.lo >= t:
                            add(dim, True)
                        elif d.hi < t:
                            add(dim, False)
            if dim in self.binary_bits:
                i, j = self.binary_bits[dim]
                x = self.objects[i]
                d = eff(i)
                if d != f.declared[i]:
                    add(dim, bit_fixed(d, x.lb, j))
            if dim not in realized:
                continue
            for sd in (dim, -dim):
                p = self.representations.predicates.get(sd)
                if p is None:
                    continue
                d = eff(p.owner)
                if p.kind == "ge":
                    v = 1 if d.lo >= p.value else (0 if d.hi < p.value else None)
                else:
                    v = 0 if not d.contains(p.value) else (1 if d.lo == d.hi == p.value else None)
                if v is not None:
                    add(dim, v if sd > 0 else 1 - v)
        candidate, stats = simplify_suffix(
            rows, fixed, literal_budget=self.session.policy.max_terms * 5
        )
        self._rewrite_stats.update(stats)
        if candidate is not None:
            # Native commit suppresses routing while active. Never change prefix
            # rows, realized IDs, caches, or a previously routed solver clause.
            del m._hard[hard0:]
            m._hard.extend(candidate)

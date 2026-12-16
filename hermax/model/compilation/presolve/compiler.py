"""Semantic compiler: symbolic intake, bounded planning and exact lowering."""

from collections import defaultdict, Counter
from .emitter import NativeEmitter, Entry, Row, Domain, edge, Ladder
from .planner import Policy
from .kernels import comparison_bounds
from .semantic import Representations, Predicate


# Production policy is fixed. Eager and batch scheduling use the same passes.
COMPILATION_POLICY = Policy(
    algebra=True, finite=True, projection=True, guarded_partitions=True,
    rounds=8, work=800000, prune_inequalities=True,
)


class SemanticCompiler(NativeEmitter):
    def __init__(self):
        super().__init__(policy=COMPILATION_POLICY)
        self.representations = Representations(self.session.facts)
        self.pred_meta = {}
        self.families = defaultdict(dict)
        self.integer_ids = set()
        self.bool_ids = {}
        self.coverage = Counter()
        self._allocation_stats = Counter()
        self.dirty_families = set()
        self._registered_encodings = set()

    def register_predicate(self, x, kind, value, dim):
        # Called at the exact definition producer, not at arbitrary model use.
        if x._is_view:
            return
        self.pred_meta.setdefault((int(dim), kind), (x, int(value)))

    def _integer(self, x, ThresholdLiterals):
        existing = self.owners.get(("int", id(x)))
        if existing is None:
            i = self._atom(("int", id(x)), x, Domain(x.lb, x.ub))
            self.integer_ids.add(i)
        else:
            i = existing
        # The semantic atom needs only the declared bounds. Physical metadata
        # is recorded separately when the legacy encoder has allocated bits.
        if x._encoding_pending or x._compact_owner is not None:
            return i
        if i in self._registered_encodings:
            return i
        bits = x._threshold_lits
        if not x._binary_primary and (x.lb == x.ub or isinstance(bits, ThresholdLiterals)):
            if x.lb < x.ub and len(bits) != x.ub - x.lb:
                raise RuntimeError("unexpected ladder shape")
            self.ladders[i] = Ladder(x.lb, x.ub, 0 if x.lb == x.ub else bits.start)
        self._registered_encodings.add(i)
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
                return p, 1 if dim == sd else -1
        return None

    def _terms(self, m, c, IntVar, *, allow_conditions=False, allow_disequality=False):
        # Preserve the existing operand validation boundary. Only immutable plain
        # integer and Boolean terms are accepted. Views/nonlinear objects stay old.
        from ...expressions import PBConstraint
        if not isinstance(c, PBConstraint):
            return None
        if (c._conditions and not allow_conditions) or getattr(c, "_compiled", None) is not None:
            return None
        if c._op not in ("<=", "<", ">=", ">", "==") and not (
            allow_disequality and c._op == "!="
        ):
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
        return Row.make(a, *comparison_bounds(op, -c))

    def _guarded_entry(self, m, c, bindings, terms=None):
        """Capture a positive hard implication without learning its consequent."""
        from ...expressions import Clause
        PBConstraint, _, IntVar, ThresholdLiterals, _ = bindings

        def plain(x):
            return type(x) is IntVar and not x._is_view and x._model is m

        if isinstance(c, PBConstraint) and len(c._conditions) == 1 and c._op == "==":
            if terms is None:
                terms = self._terms(m, c, IntVar, allow_conditions=True)
            if terms is None:
                return None
            bt, it, constant = terms
            if bt or not 1 <= len(it) <= 2:
                return None
            row = self._row(m, bt, it, constant, c._op, IntVar, ThresholdLiterals)
            dim = m._lit_to_dimacs(c._conditions[0])
        elif type(c) is Clause and len(c.dimacs) == 2:
            # A signed binary clause is itself an implication. Trust only
            # producer-registered exact equality predicates, not arbitrary
            # names or a guessed interpretation of a threshold literal.
            a, b = c.dimacs
            for target, other in ((a, b), (b, a)):
                got = self.pred_meta.get((target, "eq"))
                if got is None:
                    got = m._intvar_eq_owner_by_litid.get(target)
                if got is None:
                    continue
                x, value = got
                if not plain(x):
                    continue
                i = self._integer(x, ThresholdLiterals)
                row = Row.make([(i, 1)], value, value)
                dim = -other
                break
            else:
                return None
        else:
            return None
        if not row.eq or not 1 <= len(row.a) <= 2:
            return None
        guard = (self._bool(dim), int(dim > 0))
        return Entry(row, hard=False, label="guarded_affine", guard=guard)

    @staticmethod
    def _snapshot_pb(c):
        """Freeze signed Boolean identities at the same boundary as the row.

        Plain integer operands retain their symbolic owners. A posted guard or
        term must not change meaning if the caller later mutates a Literal.
        """
        from ...expressions import Literal, PBConstraint, PBExpr, Term

        if not (c._conditions or c._lhs.terms or c._rhs.terms):
            return c

        def literal(lit):
            return Literal(lit._model, lit.id, lit.name, lit.polarity)

        def operand(side):
            return PBExpr._from_terms_trusted(
                c._model, [Term._unsafe_new(t.coefficient, literal(t.literal)) for t in side.terms],
                side.constant, int_terms=side.int_terms, collapsed=side._collapsed,
            )

        return PBConstraint(
            c._model, operand(c._lhs), c._op, operand(c._rhs),
            conditions=tuple(literal(g) for g in c._conditions),
        )

    def _scoped_entry(self, m, c, bindings, terms=None):
        """Schedule a supported scoped affine descriptor, but never learn it as hard."""
        PBConstraint, _, IntVar, _, _ = bindings
        if not isinstance(c, PBConstraint) or not (c._conditions or c._op == "!="):
            return None
        if terms is None:
            terms = self._terms(m, c, IntVar, allow_conditions=True, allow_disequality=True)
        if terms is None or not terms[1]:
            return None
        if self.session.policy.guarded_partitions:
            entry = self._guarded_entry(m, c, bindings, terms)
            if entry is not None:
                return entry
        return Entry(Row.make(()), hard=False, label="scoped_affine")

    def _capture_opaque(self, m, c):
        """Schedule exact native lowering without claiming arithmetic facts."""
        from ...expressions import (
            Clause, ClauseGroup, DeferredClauseGroup, Literal, PBConstraint,
            _snapshot_formula, _requires_semantic_barrier,
        )

        # A packed Boolean definition already has a physical encoding. Do
        # not move its enforcement out of the transactional native PB path.
        # With no pending integer owners, only a new semantic integer
        # predicate can still need deferred lowering.
        if not (m._pending_integer_encodings or m._pending_products):
            # A derived expression may itself introduce a new integer owner,
            # even if every existing primary integer is already compiled.
            arithmetic = isinstance(c, PBConstraint) and (
                c._lhs.int_terms or c._rhs.int_terms
            )
            if not arithmetic and not _requires_semantic_barrier(c):
                if isinstance(c, Literal):
                    ids = (c.id,)
                elif type(c) is Clause:
                    ids = c.dimacs
                elif type(c) is ClauseGroup:
                    ids = (d for row in c._clauses for d in row)
                elif isinstance(c, PBConstraint):
                    ids = (lit.id for lit in (
                        *(t.literal for side in (c._lhs, c._rhs) for t in side.terms),
                        *c._conditions,
                    ))
                else:
                    return False
                # A Boolean wrapper may hide a deferred integer definition,
                # even if all existing primary owners have been compiled.
                if not m._definitions.requires_compilation(ids):
                    if not isinstance(c, Literal) or c.id in m._realized_literal_defs:
                        return False
                    if not any((d, kind) in self.pred_meta
                               for d in (c.id, -c.id) for kind in ("ge", "eq")):
                        return False

        if isinstance(c, PBConstraint):
            if c._compiled is not None:
                return False
            # Keep validation at posting, even for opaque arithmetic.
            m._validate_integral_pbexpr(c._lhs)
            m._validate_integral_pbexpr(c._rhs)
            if not (c._lhs.int_terms or c._rhs.int_terms or any(
                t.literal.id in m._pending_literal_defs
                for side in (c._lhs, c._rhs) for t in side.terms
            ) or any(g.id in m._pending_literal_defs for g in c._conditions)):
                return False
            payload = self._snapshot_pb(c)
        elif isinstance(c, Literal):
            if c.id not in m._pending_literal_defs:
                return False
            payload = Clause._from_dimacs_trusted(m, (m._lit_to_dimacs(c),))
        elif isinstance(c, DeferredClauseGroup):
            if c._compiled is not None:
                return False
            payload = _snapshot_formula(c)
        elif type(c) is Clause or type(c) is ClauseGroup:
            rows = (c.dimacs,) if type(c) is Clause else c._enforcement_rows()
            if not any(abs(d) in m._pending_literal_defs for row in rows for d in row):
                return False
            payload = _snapshot_formula(c)
        else:
            return False
        self._post(m, Entry(Row.make(()), hard=False, label="native_opaque"), payload)
        self.coverage["opaque_postings"] += 1
        return True

    def _post(self, m, entry, payload):
        self.session.eager = bool(m._auto_commit_pb)
        self.session.post(entry, payload)

    def capture(self, m, c, bindings=None):
        self.check()
        if self.active:
            return False
        from ...expressions import Clause, Literal, _snapshot_formula
        from .native_metadata import (
            SemanticComparison, SemanticReification, SemanticGlobal,
            SemanticAffineGlobal, SemanticDistinct,
        )

        b = bindings or self.bindings()
        PBConstraint, _, IntVar, ThresholdLiterals, hard_order = b
        if isinstance(c, Literal):
            if not m._pending_integer_encodings:
                return self._capture_opaque(m, c)
            dim = m._lit_to_dimacs(c)
            if not any((sd, kind) in self.pred_meta
                       for sd in (dim, -dim) for kind in ("ge", "eq")):
                return self._capture_opaque(m, c)
            info = self._pred(m, dim, IntVar, ThresholdLiterals)
            if info is not None:
                p, sign = info
                x = self.objects[p.owner]
                if x._encoding_pending:
                    if p.kind == "ge":
                        row = Row.make([(p.owner, 1)],
                                       p.value if sign > 0 else None,
                                       p.value - 1 if sign < 0 else None)
                        entry = Entry(row, label="lazy_scalar")
                    elif sign > 0:
                        entry = Entry(Row.make([(p.owner, 1)], p.value, p.value),
                                      label="lazy_scalar")
                    else:
                        entry = Entry(Row.make(()), hard=False, label="lazy_scalar")
                    self._post(m, entry, Clause._from_dimacs_trusted(m, (dim,)))
                    self.coverage["lazy_scalar_postings"] += 1
                    return True
            return self._capture_opaque(m, c)
        if type(c) is SemanticComparison:
            c = c._pending_comparison()
            if c is None:
                return False
        if type(c) is SemanticReification:
            parts = c._pending_parts()
            if parts is None:
                return False
            pending = []
            for part in parts:
                part = self._snapshot_pb(part)
                entry = self._scoped_entry(m, part, b)
                if entry is None:
                    return self._capture_opaque(m, c)
                pending.append((entry, part))
            for entry, part in pending:
                self._post(m, entry, part)
            self.coverage["reified_postings"] += 1
            return True

        if not isinstance(c, PBConstraint):
            if (
                type(c) in (SemanticGlobal, SemanticAffineGlobal, SemanticDistinct)
                and c._compiled is None
                and c._negative is not None
                and (type(c) is not SemanticDistinct or c._arithmetic_valid())
            ):
                if type(c) is SemanticAffineGlobal:
                    # These rows are enforced by the retained global payload.
                    # They participate in the same bound propagation as
                    # independently posted arithmetic, without duplicate CNF.
                    for comparison in c._arithmetic_rows:
                        terms = self._terms(m, comparison, IntVar)
                        if terms is None:
                            continue
                        bt, it, constant = terms
                        row = self._row(m, bt, it, constant, comparison._op,
                                           IntVar, ThresholdLiterals)
                        self._post(m, Entry(row, label="native_global_affine"), None)
                self._post(m, Entry(Row.make(()), hard=False, label="native_global"),
                                  _snapshot_formula(c))
                self.coverage["deferred_globals"] += 1
                return True
            if self.session.policy.guarded_partitions:
                entry = self._guarded_entry(m, c, b)
                if entry is not None:
                    self._post(m, entry, _snapshot_formula(c))
                    self.coverage["guarded_postings"] += 1
                    return True
            return self._capture_opaque(m, c)

        if getattr(c, "_compiled", None) is not None:
            return False
        if not c._conditions:
            from ...globals.nonlinear import hard_abs_upper_bound

            bound = hard_abs_upper_bound(c)
            if bound is not None:
                source, limit = bound
                if not source._is_view:
                    i = self._integer(source, ThresholdLiterals)
                    self._post(m, Entry(Row.make([(i, 1)], -limit, limit),
                                            label="absolute_upper"), c)
                    m._structure_facts.record_abs_upper(source, limit)
                    return True
        # Validate before snapshotting unsupported operands. The ordinary
        # compiler remains the authority for those shapes and their errors.
        if c._conditions or c._op == "!=":
            t = self._terms(m, c, IntVar, allow_conditions=True, allow_disequality=True)
            if t is None or not t[1]:
                return self._capture_opaque(m, c)
            c = self._snapshot_pb(c)
            entry = self._scoped_entry(m, c, b, t)
            if entry is None:
                return False
            self._post(m, entry, c)
            self.coverage["scoped_postings"] += 1
            if entry.guard is not None:
                self.coverage["guarded_postings"] += 1
            return True
        t = self._terms(m, c, IntVar)
        if t is None:
            return self._capture_opaque(m, c)
        bt, it, constant = t
        # Keep pure Boolean PB/Card on the existing shared normalized queue.
        if not it and not any(
            self._pred(m, d, IntVar, ThresholdLiterals) is not None for _, d in bt
        ):
            return self._capture_opaque(m, c)
        c = self._snapshot_pb(c)
        r = self._row(m, bt, it, constant, c._op, IntVar, ThresholdLiterals)
        h = hard_order(c)
        order = h is not None and edge(r) is not None and all(i in self.ladders for i, _ in r.a)
        if order:
            u, v, w = edge(r)
            left, right, offset = h
            if self.objects[v] is not left or self.objects[u] is not right or w != -offset:
                return False
        self._post(m, Entry(r, order=order), c)
        self.coverage["semantic_postings"] += 1
        return True

    def observe_unit(self, m, c, bindings=None, literal_type=None):
        if self.active:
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
                f.record_domain(p.owner, Domain.finite(keep) if keep else None)

    def _distinct_atoms(self, m, c, bindings, distinct_type=None):
        if distinct_type is None:
            from .native_metadata import SemanticDistinct as distinct_type
        _, _, IntVar, ThresholdLiterals, _ = bindings
        if type(c) is distinct_type and c._negative is not None and c._arithmetic_valid():
            xs = c._arithmetic_items
            if all(type(x) is IntVar and not x._is_view and x._model is m for x in xs):
                return tuple(self._integer(x, ThresholdLiterals) for x in xs)
        return ()

    def observe_post(self, m, c, bindings=None, relation_type=None, distinct_type=None):
        if self.active:
            return
        atoms = self._distinct_atoms(m, c, bindings or self.bindings(), distinct_type)
        if atoms:
            self.session.facts.record_distinct(atoms)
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
            r = self._row(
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

    def _factor_ordered_exclusions(self, m, bindings):
        """Recognize complete families before native disequality lowering."""
        from ...expressions import DeferredClauseGroup
        from .ordered_forbidden import recognize, encode

        pending = self.session.pending
        if len(pending) < 25 or len(pending) > 10000:
            return [], 0
        PBConstraint, _, IntVar, _, _ = bindings
        orders, disequalities = [], []
        for pos, (entry, payload) in enumerate(pending):
            if entry.hard:
                ed = edge(entry.row)
                if ed is not None:
                    u, v, w = ed
                    if w < 0 and u in self.integer_ids and v in self.integer_ids:
                        orders.append((v, u))
                continue
            if (not isinstance(payload, PBConstraint) or payload._op != "!="
                    or payload._conditions or payload._compiled is not None):
                continue
            terms = self._terms(m, payload, IntVar, allow_disequality=True)
            if terms is None:
                continue
            bt, it, constant = terms
            if bt or not 3 <= len(it) <= 6:
                continue
            merged = defaultdict(int)
            for a, x in it:
                i = self.owners.get(("int", id(x)))
                if i is None or i not in self.integer_ids:
                    break
                merged[i] += a
            else:
                items = tuple((i, a) for i, a in merged.items() if a)
                if len(items) == 3:
                    disequalities.append((pos, items, -constant))
        families = recognize(orders, disequalities, self.session.facts.declared)
        replaced = []
        count = 0
        for family in families:
            owners = tuple(self.objects[i] for i in family.owners)
            payload = DeferredClauseGroup(
                m, lambda xs=owners, rows=family.forbidden: encode(m, xs, rows),
                semantic_deferred=True,
            )
            # Preserve the entry indices and keep masks. The replacement is
            # opaque hard enforcement; the old scoped rows carry no facts.
            for pos in family.positions:
                old = pending[pos]
                replaced.append((pos, old))
                pending[pos] = (old[0], None)
            pending.append((Entry(Row.make(()), hard=False, label="ordered_forbidden"), payload))
            count += len(family.positions)
        return replaced, count

    def _share_affine_reifications(self, m, bindings, replaced):
        """Share only complete, unguarded hard definitions in the pending batch.

        Entries remain as semantic facts: the retained witness and indicator
        equivalence enforce their original implications. Never mutate the
        literal identity or the native definition caches.
        """
        from ...expressions import ClauseGroup
        from .reification_sharing import equality_key, plan_reification_sharing

        pending = self.session.pending
        if not 4 <= len(pending) <= 10000:
            return 0
        PBConstraint, _, IntVar, _, _ = bindings

        def descriptors():
            for entry, payload in pending:
                if (
                    entry.hard or not isinstance(payload, PBConstraint)
                    or payload._op not in ("==", "!=")
                    or len(payload._conditions) != 1
                    or payload._lhs.terms or payload._rhs.terms
                    or len(payload._lhs.int_terms) + len(payload._rhs.int_terms) > 8
                ):
                    yield None
                    continue
                terms = self._terms(m, payload, IntVar, allow_conditions=True,
                                    allow_disequality=True)
                if terms is None:
                    yield None
                    continue
                bt, it, constant = terms
                if bt:
                    yield None
                    continue
                key = equality_key(((id(x), a) for a, x in it), -constant)
                if key is None:
                    yield None
                    continue
                yield key, payload._op, m._lit_to_dimacs(payload._conditions[0])

        plan = plan_reification_sharing(descriptors())
        for pos, rows in plan:
            payload = ClauseGroup._from_dimacs_trusted(m, rows) if rows else None
            for index, replacement in ((pos, payload), (pos + 1, None)):
                old = pending[index]
                replaced.append((index, old))
                pending[index] = (old[0], replacement)
        return len(plan)

    def flush(self, m, *, route=True, bindings=None, identity=None):
        self.check()
        if self.active:
            return
        b = bindings or self.bindings()
        n = len(self.session.pending)
        if not n:
            # There is no symbolic payload to emit. The native PB stage owns
            # its rollback and retry contract. Publish shadow facts only after
            # that stage succeeds, rather than poisoning a semantic session
            # which has not emitted anything.
            try:
                shadows = self._shadow_pending(m, b)
                super().flush(m, route=route, bindings=b, identity=identity)
                for entry, _ in shadows:
                    self.session.facts.record_committed(entry.row)
            finally:
                self.representations.reset_budget()
            return None
        committed_globals = tuple(c for entry, c in self.session.pending
                                  if entry.label == "native_global")
        self.session.eager = bool(m._auto_commit_pb)
        replaced = []
        factored = shared = 0
        try:
            if not self.session.eager:
                replaced, factored = self._factor_ordered_exclusions(m, b)
                shared = self._share_affine_reifications(m, b, replaced)
            self.session.pending.extend(self._shadow_pending(m, b))
            guarded_stats = dict(
                affine_batch_work=0, conservation_rows=0, conservation_work=0,
                demand_projection_work=0, gated_product_work=0,
                conditional_product_work=0,
            )
            demand_counts = Counter()
            pending_intake = None
            if not self.session.eager and self.session.policy.guarded_partitions:
                from .affine_batch import derive_guarded_rows
                from .guarded import PendingGuarded
                from ...expressions import DeferredClauseGroup

                pending_intake = PendingGuarded()
                rows, scopes, guarded_stats, demand_counts = derive_guarded_rows(
                    (entry for entry, _ in self.session.pending),
                    self.session.facts.declared, self.integer_ids, self.bool_ids,
                    self.session.facts.ranges, work=self.session.policy.work, pending=pending_intake,
                )
                for row, kind in rows:
                    self.session.pending.append((
                        Entry(row, label=kind), self._arithmetic_payload(m, row),
                    ))

                # Scoped deductions are implications, never permanent facts.
                for cutoff, cuts in scopes:
                    condition = self._arithmetic_payload(m, cutoff)
                    consequences = tuple(self._arithmetic_payload(m, r) for r in cuts)

                    def build(condition=condition, consequences=consequences):
                        selector = m.bool()
                        result = condition.implies(selector)._compile_clauses()
                        for consequence in consequences:
                            result = result & consequence.only_if(selector)._compile_clauses()
                        return result

                    payload = DeferredClauseGroup(m, build, semantic_deferred=True)
                    self.session.pending.append((
                        Entry(Row.make(()), hard=False, label="conditional_product"), payload,
                    ))
            # Every predicate here was supplied by an existing exact definition.
            # Complete families yield two algebraic facts; incomplete ones do not.
            for i in sorted(self.dirty_families):
                self.representations.partition(i, self.families[i])
            self.dirty_families.clear()
            eos = ()
            guarded = ()
            selection = None
            if self.session.policy.guarded_partitions:
                def groups_for(guard):
                    i, active = guard
                    bit = self.bool_ids.get(i)
                    if bit is None:
                        return ()
                    return m._structure_facts.eo.containing(bit if active else -bit)

                def resolve(dim):
                    i = self.owners.get(("bool", abs(dim)))
                    return None if i is None else (i, int(dim > 0))

                policy = self.session.policy
                work = policy.eager_work if self.session.eager else policy.work
                selection = self.session.facts.guarded.select(
                    (entry for entry, _ in self.session.pending),
                    groups_for, resolve, work=min(work // 8, 50_000), pending=pending_intake,
                )
                eos, guarded = selection.groups, selection.rows
            p = super().flush(
                m,
                route=route,
                bindings=b,
                identity=identity,
                exact_one_groups=eos,
                guarded_rows=guarded,
                pending_distinct=tuple(
                    v for c in committed_globals if (v := self._distinct_atoms(m, c, b))
                ),
            )
        except BaseException:
            if not self.session.poisoned:
                for pos, original in replaced:
                    self.session.pending[pos] = original
                del self.session.pending[n:]
            raise
        finally:
            self.representations.reset_budget()
        if p is not None:
            if not p.conflict:
                for c in committed_globals:
                    self.observe_post(m, c, bindings=b)
            if selection is not None:
                self.last.update(
                    guarded_selection_work=selection.work,
                    guarded_selection_exhausted=int(selection.exhausted),
                    guarded_groups=len(selection.groups),
                    guarded_rows=len(selection.rows),
                )
            self.last.update(guarded_stats)
            self.last.update(ordered_exclusions_factored=factored,
                             affine_reifications_shared=shared)
            self.coverage.update(demand_counts)
            self.last.update(demand_counts)
            self.coverage["ordered_exclusions_factored"] += factored
            self.coverage["affine_reifications_shared"] += shared
            self.last.update(self._allocation_stats)
            self._allocation_stats.clear()
        return p

    def _arithmetic_payload(self, m, row):
        """Translate a certified physical-owner row into a native comparison."""
        from ...expressions import PBExpr, Term

        terms, integers = [], []
        for i, a in row.a:
            if i in self.integer_ids:
                integers.append((a, self.objects[i]))
            else:
                terms.append(Term(a, m._dimacs_to_lit(self.bool_ids[i])))
        expr = PBExpr(m, terms, 0, int_terms=integers)
        if row.eq:
            return expr == row.lo
        if row.lo is not None and row.hi is None:
            return expr >= row.lo
        if row.hi is not None and row.lo is None:
            return expr <= row.hi
        raise ValueError("expected equality or one-sided arithmetic row")

    def _post_payload(self, m, entry, payload, bindings):
        """One local rewrite at emission, using declared domains only.

        Never use plan.narrowed: its proofs may rely on the very assertion
        being rewritten. The semantic entry retains the original meaning.
        Soft/inspected formulas, Boolean terms and derived views stay native.
        """
        from ...expressions import PBExpr
        from .queries import simplify_affine

        PBConstraint, ClauseGroup, IntVar, _, _ = bindings
        if (
            entry.order or not isinstance(payload, PBConstraint)
            or payload._lhs.terms or payload._rhs.terms
            or not 1 <= len(payload._lhs.int_terms) + len(payload._rhs.int_terms) <= 32
        ):
            return super()._post_payload(m, entry, payload, bindings)
        terms = self._terms(m, payload, IntVar, allow_conditions=True, allow_disequality=True)
        if terms is None:
            return super()._post_payload(m, entry, payload, bindings)
        _, integers, constant = terms
        merged = {}
        for a, x in integers:
            i = id(x)
            merged[i] = (x, a + (merged[i][1] if i in merged else 0))
        result = simplify_affine(
            tuple((i, a) for i, (x, a) in merged.items() if a),
            {i: Domain(x.lb, x.ub) for i, (x, a) in merged.items() if a},
            payload._op, -constant,
        )
        if result is None:
            return super()._post_payload(m, entry, payload, bindings)
        if isinstance(result, bool):
            if not result:
                row = tuple(-m._lit_to_dimacs(g) for g in payload._conditions)
                m._post_hard_now(ClauseGroup._from_dimacs_trusted(m, (row,)))
            self.coverage["local_affine_constants"] += 1
            return
        coefficients, op, rhs = result
        lhs = PBExpr(m, [], 0, int_terms=[(a, merged[i][0]) for i, a in coefficients])
        reduced = PBConstraint(m, lhs, op, PBExpr(m, [], rhs), conditions=payload._conditions)
        m._post_hard_now(reduced)
        self.coverage["local_affine_clipped"] += 1

    def _substitute_payloads(self, m, plan, payloads, bindings):
        """Keep exact equality witnesses; replace only pure integer assertions."""
        from .queries import substitute_rows

        PBConstraint, _, _, _, _ = bindings
        if self.session.eager:
            return payloads
        rows = [e.row if take and e.hard and not e.label and not e.order
                and 1 <= len(e.row.a) <= 32
                and isinstance(p, PBConstraint) and p._compiled is None
                and not (p._conditions or p._lhs.terms or p._rhs.terms)
                and all(i in self.integer_ids for i, _ in e.row.a) else None
                for take, e, p in zip(plan.keep, plan.entries, payloads)]
        if not any(r is not None and len(r.a) >= 3 for r in rows):
            return payloads
        widths = {i: max(1, x.ub-x.lb) for i in
                  {i for r in rows if r is not None for i, _ in r.a}
                  for x in (self.objects[i]._physical_integer(),)}
        facts = self.session.facts
        def history(i):
            return (facts.rows[k].row for k in reversed(facts.incidence.get(i, ())[-8:]))
        out = list(payloads)
        for k, r in substitute_rows(rows, history, widths):
            out[k] = self._arithmetic_payload(m, r)
            self.coverage["affine_substitutions"] += 1
        return out

    def _compact_payloads(self, m, plan, payloads, bindings):
        """Restrict a primary domain once, then cofactor its weighted functions.

        The original hard conjunction implies every selected restriction.
        Replacing its functions under that restriction preserves the conjunction,
        unlike using inferred bounds to delete the premises themselves.
        """
        from ...expressions import PBExpr, Term
        from .semantic import compact_function, forbidden_runs

        PBConstraint, _, _, _, _ = bindings
        payloads = self._substitute_payloads(m, plan, payloads, bindings)
        if self.session.eager or not plan.narrowed:
            return payloads
        # Only actual holes in an order-encoded primary domain. Reuse its
        # existing membership encoder; do not build a parallel domain encoding.
        domains = {}
        for i, d in plan.narrowed.items():
            if i not in self.integer_ids or d.vals is None or d.size < 2:
                continue
            x = self.objects[i]
            owner = x._physical_integer()
            if owner._binary_primary or (owner.lb, owner.ub) != (d.lo, d.hi):
                continue
            if d.size < owner.ub - owner.lb + 1:
                domains[i] = (d, tuple(forbidden_runs(Domain(owner.lb, owner.ub), d)))
        if not domains:
            return payloads
        used = set()

        def rewrite(side):
            groups = defaultdict(list)
            constant = side.constant
            rest = []
            for t in side.terms:
                dim = m._lit_to_dimacs(t.literal)
                got = self.pred_meta.get((abs(dim), "ge"))
                if got is None:
                    rest.append(t)
                    continue
                x, v = got
                i = self.owners.get(("int", id(x)))
                if i not in domains:
                    rest.append(t)
                    continue
                groups[i].append((t, Predicate(i, "ge", v, abs(dim)), dim))
            changed = False
            for i, terms in groups.items():
                d, gaps = domains[i]
                # A cut costs at most one binary clause; charge it even if
                # shared with another row. Only cofactor substantial reductions.
                if len(terms) <= 2 * (d.size + len(gaps)):
                    rest.extend(t for t, _, _ in terms)
                    continue
                coeffs = [(t.coefficient if dim > 0 else -t.coefficient, p)
                          for t, p, dim in terms]
                compact = compact_function(d.vals, coeffs)
                if compact is None:
                    rest.extend(t for t, _, _ in terms)
                    continue
                base, new = compact
                if len(terms) <= 2 * (len(new) + len(gaps)):
                    rest.extend(t for t, _, _ in terms)
                    continue
                constant += base + sum(t.coefficient for t, _, dim in terms if dim < 0)
                rest.extend(Term(w, m._dimacs_to_lit(dim)) for w, dim in new)
                used.add(i)
                changed = True
                self.coverage["sparse_function_terms_removed"] += len(terms) - len(new)
            if not changed:
                return side
            return PBExpr._from_terms_trusted(
                m, rest, constant, int_terms=side.int_terms, collapsed=side._collapsed
            )

        out = list(payloads)
        left = self.session.policy.max_terms
        for k, (take, entry, p) in enumerate(zip(plan.keep, plan.entries, payloads)):
            if (not take or not entry.hard or not isinstance(p, PBConstraint)
                    or p._conditions or p._compiled is not None):
                continue
            left -= len(p._lhs.terms) + len(p._rhs.terms) + 1
            if left < 0:
                break
            lhs, rhs = rewrite(p._lhs), rewrite(p._rhs)
            if lhs is not p._lhs or rhs is not p._rhs:
                out[k] = PBConstraint(m, lhs, p._op, rhs)
        for i in sorted(used):
            d, _ = domains[i]
            owner = self.objects[i]._physical_integer()
            m._post_hard_now(owner.is_in(d.vals))
        return out

    def _select_integer_encodings(self, model, plan):
        """Commit narrower physical intervals before lowering retained rows.

        The plan describes the entire permanent conjunction. Enforcing its
        proven interval as the primary domain is a valid strengthening, even
        if the planner subsequently drops a redundant row. No scoped row
        alone can narrow an integer. A selected representation never changes.
        """
        facts = self.session.facts
        selected = removed = 0
        # Iterate only narrowed atoms, not every variable in the model.
        for i, d in sorted(plan.narrowed.items()):
            if i not in self.integer_ids:
                continue
            x = self.objects[i]
            if x._select_compact_encoding(d.lo, d.hi):
                selected += 1
                removed += (facts.declared[i].hi - facts.declared[i].lo) - (d.hi - d.lo)
        if selected:
            self._allocation_stats.update(compact_integers=selected, compact_span_removed=removed)

    def _realize_dropped(self, m, c, bindings):
        from ...expressions import Clause
        if isinstance(c, Clause):
            m._ensure_deferred_defs_in_group((c.dimacs,))
            return
        _, _, IntVar, _, _ = bindings
        t = self._terms(m, c, IntVar)
        if t is not None and t[0]:
            m._ensure_deferred_defs_in_group((tuple(d for _, d in t[0]),))

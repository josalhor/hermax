"""Exact bounded nonlinear operations, compiled to clauses and linear PB sums."""

from hermax.internal.operation_cache import _Identity
from ..expressions import (
    AbsExpr,
    PBExpr,
    PBConstraint,
    Term,
    Literal,
    Clause,
    ClauseGroup,
    _LazyIntExpr,
    _ensure_model,
)
from ..variables import IntVar
from ..integer.binary import compile_pb


_PRODUCT_TABLE_PAIRS = 64
_SQUARE_TABLE_VALUES = 32
# Bound work before falling back to the shared product encoding.
_PRODUCT_MAX_CUTS = 4
_PRODUCT_MAX_RUNS = 64


def _validate(model, value):
    if not isinstance(value, (IntVar, Literal, _LazyIntExpr, PBExpr, Term, int)):
        raise TypeError("Expected an integer variable, Boolean literal, or integer expression.")
    _ensure_model(model, value.literal if isinstance(value, Term) else value)
    expression_bounds(value)


def expression_bounds(value):
    """Static integer bounds without realizing lazy derived expressions."""
    if isinstance(value, (IntVar, _LazyIntExpr)):
        return value.lb, value.ub
    if isinstance(value, int):
        return int(value), int(value)
    expr = PBExpr.from_item(value)
    if not isinstance(expr.constant, int):
        raise TypeError("Nonlinear operations require integer-valued expressions.")
    constant = expr.constant
    coefficients = {}
    for term in expr.terms:
        c = term.coefficient
        if not isinstance(c, int):
            raise TypeError("Nonlinear operations require integer-valued expressions.")
        if not term.literal.polarity:
            constant += c
            c = -c
        index = term.literal.id
        coefficients[index] = coefficients.get(index, 0) + c
    lo = constant + sum(min(0, c) for c in coefficients.values())
    hi = constant + sum(max(0, c) for c in coefficients.values())
    lazy = {}
    for c, source in expr.int_terms:
        if not isinstance(c, int):
            raise TypeError("Nonlinear operations require integer-valued expressions.")
        key = id(source)
        old = lazy.get(key)
        lazy[key] = (source, c + (old[1] if old else 0))
    for source, c in lazy.values():
        a, b = source.lb, source.ub
        lo += min(c * a, c * b)
        hi += max(c * a, c * b)
    return lo, hi


def _canonical(model, value):
    expr = PBExpr.from_item(value)._realize_int_terms(model)
    constant = expr.constant
    coefficients = {}
    for term in expr.terms:
        c = term.coefficient
        if not term.literal.polarity:
            constant += c
            c = -c
        coefficients[term.literal.id] = coefficients.get(term.literal.id, 0) + c
    terms = tuple(sorted((i, c) for i, c in coefficients.items() if c))
    normalized = PBExpr(model, [Term(c, model._dimacs_to_lit(i)) for i, c in terms], constant)
    return normalized, (terms, constant)


def _linear_integer(model, value):
    if isinstance(value, _LazyIntExpr):
        value = value._realize()
    if isinstance(value, (IntVar, Literal, int)):
        return model.as_int(value)
    lo, hi = expression_bounds(value)
    expr, key = _canonical(model, value)
    if not expr.terms:
        return model.as_int(expr.constant)

    def build():
        out = model.int(model._reserve_name(None), lo, hi)
        out._register_value_definition(model._compile_pb_compare(PBExpr.from_item(out), "==", expr))
        return out

    return model._operation_cache.get_or_create((_linear_integer, key), build)


def _named(result, name):
    if name is not None and isinstance(result, _Product):
        return _Product(result._left, result._right, result.lb, result.ub, name, result)
    return result if name is None else IntVar._from_offset(result, 0, name)


def _and(model, a, b):
    from ..compilation.circuit import ExactCircuit

    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.and2(model._dimacs_to_lit(a), model._dimacs_to_lit(b))
    return None if result is False else result


def _mask(model, control, source):
    out = model.int(model._reserve_name(None), min(0, source.lb), max(0, source.ub))
    clauses = []
    if not out._binary_primary and not source._binary_primary:
        for k in range(out.lb + 1, out.ub + 1):
            y = out >= k
            if k <= source.lb:
                clauses.extend(model._equiv_literals_group(y, control)._enforcement_rows())
            elif k > source.ub:
                clauses.extend(model._equiv_literals_group(y, ~control)._enforcement_rows())
            else:
                x = source >= k
                if k > 0:
                    clauses.extend(
                        [
                            Clause(model, [~y, control]),
                            Clause(model, [~y, x]),
                            Clause(model, [y, ~control, ~x]),
                        ]
                    )
                else:
                    clauses.extend(
                        [
                            Clause(model, [control, y]),
                            Clause(model, [~x, y]),
                            Clause(model, [~y, ~control, x]),
                        ]
                    )
        out._register_value_definition(ClauseGroup(model, clauses))
    elif source.lb == 0 and out._binary_primary:
        for yi, xi in zip(out._get_binary_view(), source._get_binary_view()):
            y, x = model._dimacs_to_lit(yi), model._dimacs_to_lit(xi)
            clauses.extend(
                [
                    Clause(model, [~y, control]),
                    Clause(model, [~y, x]),
                    Clause(model, [y, ~control, ~x]),
                ]
            )
        out._register_value_definition(ClauseGroup(model, clauses))
    else:
        terms = [source.lb * control]
        c = model._lit_to_dimacs(control)
        for i, bit in enumerate(source._get_binary_view()):
            gate = _and(model, c, bit)
            if gate is not None:
                terms.append((1 << i) * gate)
        from ..expressions import sum_expr

        out._register_value_definition(
            compile_pb(model, PBExpr.from_item(out), "==", sum_expr(terms))
        )
    return out


def product(model, left, right, name=None):
    _validate(model, left)
    _validate(model, right)
    if name is not None:
        model._assert_names_available(name)
    a, b = _linear_integer(model, left), _linear_integer(model, right)
    if id(a) > id(b):
        a, b = b, a
    key = (product, _Identity(a), _Identity(b))

    def build():
        if a.lb == a.ub or b.lb == b.ub:
            constant, other = (a.lb, b) if a.lb == a.ub else (b.lb, a)
            return model.as_int(0) if constant == 0 else model.scale(other, constant)
        if a.lb == b.lb == 0 and a.ub == b.ub == 1:
            gate = _and(model, a._get_binary_view()[0], b._get_binary_view()[0])
            return model.as_int(0) if gate is None else model.as_int(gate)
        if a.lb == 0 and a.ub == 1:
            return _mask(model, model._dimacs_to_lit(a._get_binary_view()[0]), b)
        if b.lb == 0 and b.ub == 1:
            return _mask(model, model._dimacs_to_lit(b._get_binary_view()[0]), a)
        square = a._encoding_owner() is b._encoding_owner() and a.lb == b.lb
        corners = [x * y for x in (a.lb, a.ub) for y in (b.lb, b.ub)]
        lo, hi = min(corners), max(corners)
        if square:
            lo = 0 if a.lb <= 0 <= a.ub else min(a.lb * a.lb, a.ub * a.ub)
        if not square:
            return _Product(a, b, lo, hi, model._reserve_name(None))
        out = model.int(model._reserve_name(None), lo, hi)
        _define_product(model, out, a, b, square=True)
        return out

    return _named(model._operation_cache.get_or_create(key, build), name)


def _define_product(model, out, a, b, square=False):
    if square and a.ub - a.lb + 1 <= _SQUARE_TABLE_VALUES:
        definition = model.table([a, out], allowed=[(v, v * v) for v in range(a.lb, a.ub + 1)])
    elif (a.ub - a.lb + 1) * (b.ub - b.lb + 1) <= _PRODUCT_TABLE_PAIRS:
        definition = model.table(
            [a, b, out],
            allowed=[(x, y, x * y) for x in range(a.lb, a.ub + 1) for y in range(b.lb, b.ub + 1)],
        )
    else:
        from ..expressions import sum_expr

        ax, by = a._get_binary_view(), b._get_binary_view()
        terms = [a.lb * b.lb]
        terms.extend((b.lb << i) * model._dimacs_to_lit(bit) for i, bit in enumerate(ax) if b.lb)
        terms.extend((a.lb << j) * model._dimacs_to_lit(bit) for j, bit in enumerate(by) if a.lb)
        for i, x in enumerate(ax):
            for j, y in enumerate(by):
                gate = _and(model, x, y)
                if gate is not None:
                    terms.append((1 << (i + j)) * gate)
        definition = compile_pb(model, PBExpr.from_item(out), "==", sum_expr(terms))
    out._register_value_definition(definition)


class _Product(IntVar):
    """Integer whose encoding slots are initialized on first use of its bits."""

    __slots__ = ("_left", "_right", "_source", "_binary", "_ready", "_cuts", "_compiled")

    def __init__(self, left, right, lb, ub, name, source=None):
        self._model = model = left._model
        model._reserve_container_name(name)
        self.name, self.lb, self.ub = name, lb, ub
        self._left, self._right = left, right
        self._source = source
        self._ready = False
        self._compiled = 0
        threshold = model._binary_min_domain
        self._binary = threshold is not None and ub - lb + 1 >= threshold
        self._cuts = {} if source is None else source._cuts
        if source is None:
            model._pending_products.append(self)

    @property
    def encoding(self):
        if self._source is not None:
            return self._source.encoding
        return "binary" if self._binary else "order"

    def _decode(self, assignment):
        # Works even for solutions saved before the bits were allocated.
        return assignment[self._left] * assignment[self._right]

    def __getattr__(self, name):
        if name not in IntVar.__slots__:
            raise AttributeError(name)
        self._materialize()
        return object.__getattribute__(self, name)

    def _materialize(self):
        if self._ready:
            return
        if self._source is not None:
            self._initialize_offset(self._source, 0, self.name)
            self._ready = True
            return
        self._allocate_encoding(self._model, self.name, self.lb, self.ub, self._binary)
        self._ready = True
        _define_product(self._model, self, self._left, self._right)

    def _compile_product(self):
        # If arithmetic needs the integer, reuse its bits for every pending
        # comparison. Previously exported comparisons are already exact.
        if not self._cuts:
            self._materialize()
        model = self._model
        for i, (k, signal) in enumerate(self._cuts.items()):
            if i < self._compiled:
                continue
            if self._ready or not _project_le(self, k, signal):
                self._materialize()
                above = super()._cmp_lit(">=", k + 1)
                model._hard.extend(
                    (Clause(model, [above, signal]), Clause(model, [~above, ~signal]))
                )
            else:
                for other, previous in self._cuts.items():
                    if other == k:
                        break
                    pair = [~previous, signal] if other < k else [~signal, previous]
                    model._hard.append(Clause(model, pair))
            self._compiled += 1

    def _cmp_lit(self, tag, value):
        if self._source is not None:
            return self._source._cmp_lit(tag, value)
        k = value - int(tag in ("<", ">="))
        if k not in self._cuts and not self._ready:
            if k < self.lb or k >= self.ub:
                return self._model._get_bool_constant_literal(
                    (k >= self.ub) == (tag in ("<", "<="))
                )
            if len(self._cuts) >= _PRODUCT_MAX_CUTS:
                self._materialize()
                return super()._cmp_lit(tag, value)
            if self._compiled and self._compiled == len(self._cuts):
                self._model._pending_products.append(self)
            self._cuts[k] = self._model._predicate_bool(lambda result: result[self] <= k)
        if k in self._cuts:
            return self._cuts[k] if tag in ("<", "<=") else ~self._cuts[k]
        return super()._cmp_lit(tag, value)

    def __eq__(self, value):
        if type(value) is int and self.lb <= value <= self.ub:
            if self._source is not None:
                return self._source == value
            if not self._ready:
                from .common import _and_indicator

                return _and_indicator(self._model, self >= value, self <= value)
        return super().__eq__(value)


def _project_le(out, k, signal):
    """Split by sign and cover each monotone region with threshold clauses."""
    model = out._model
    # For nonnegative k encode xy >= k+1 with equal signs. For negative
    # k encode xy <= k with opposite signs. Each event needs |xy| >= target.
    root = -signal.id if k >= 0 else signal.id
    x, y = out._left, out._right
    target = k + 1 if k >= 0 else -k
    plans = []
    for sx in (1, -1):
        sy = sx if k >= 0 else -sx
        lo, hi = (x.lb, x.ub) if sx > 0 else (-x.ub, -x.lb)
        yl, yh = (y.lb, y.ub) if sy > 0 else (-y.ub, -y.lb)
        if max(hi, 0) * max(yh, 0) < target:
            continue
        # The required y magnitude is constant across each quotient run.
        start = max(lo, (target - 1) // yh + 1)
        runs = []
        while start <= hi:
            q = (target - 1) // start
            end = hi if q < yl or not q else min(hi, (target - 1) // q)
            runs.append((start, end, q + 1))
            if len(runs) > _PRODUCT_MAX_RUNS:
                return False
            start = end + 1
        plans.append((sx, sy, lo, hi, yl, runs))

    def threshold(var, sign, t):
        return model._lit_to_dimacs(var >= t if sign > 0 else var <= -t)

    events, rows = [], []
    for sx, sy, lo, hi, yl, runs in plans:
        event = root if len(plans) == 1 else model.fresh_internal_bool().id
        if runs[0][0] > lo:
            rows.append((-event, threshold(x, sx, runs[0][0])))
        for start, end, cut in runs:
            # Lower corner implies success. Upper corner implies failure.
            row = [event]
            if start > lo:
                row.append(-threshold(x, sx, start))
            if cut > yl:
                ybit = threshold(y, sy, cut)
                row.append(-ybit)
                rows.append(
                    (-event, ybit, threshold(x, sx, end + 1)) if end < hi else (-event, ybit)
                )
            rows.append(tuple(row))
        events.append(event)
    if len(events) > 1:
        rows.extend((-event, root) for event in events)
        rows.append((-root, *events))
    model._register_literal_definition(signal, ClauseGroup._from_dimacs_trusted(model, rows))
    return True


def hard_abs_upper_bound(constraint):
    """Recognize a direct upper bound on the magnitude of an order integer."""
    lhs, op, rhs = constraint._lhs, constraint._op, constraint._rhs
    if op in (">=", ">"):
        lhs, rhs = rhs, lhs
        op = "<=" if op == ">=" else "<"
    if (
        op not in ("<=", "<")
        or lhs.terms
        or rhs.terms
        or rhs.int_terms
        or len(lhs.int_terms) != 1
        or lhs.constant != 0
        or type(rhs.constant) is not int
    ):
        return None
    coefficient, magnitude = lhs.int_terms[0]
    if type(coefficient) is not int or coefficient != 1 or not isinstance(magnitude, AbsExpr):
        return None
    source = magnitude._src
    if type(source) is not IntVar or source._binary_primary or not source.lb < 0 < source.ub:
        return None
    limit = rhs.constant - (op == "<")
    upper = magnitude.ub
    cutoff = source._model._binary_min_domain
    if not 0 <= limit < upper or cutoff is not None and upper + 1 >= cutoff:
        return None
    return source, limit


def absolute(model, source, name=None):
    _validate(model, source)
    if name is not None:
        model._assert_names_available(name)
    if isinstance(source, _LazyIntExpr):
        source = source._realize()
    if isinstance(source, (Literal, int)):
        source = model.as_int(source)
    lo, hi = expression_bounds(source)
    if isinstance(source, IntVar):
        if lo >= 0:
            return _named(source, name)
        if hi <= 0:
            return model.scale(source, -1, name=name)
    expr, key = _canonical(model, source)
    # abs(e) and abs(-e) share one definition.
    negative = (tuple((i, -c) for i, c in key[0]), -key[1])
    key = min(key, negative)

    def build():
        if not expr.terms:
            return model.as_int(abs(expr.constant))
        lower = lo if lo >= 0 else -hi if hi <= 0 else 0
        upper = max(abs(lo), abs(hi))
        cutoff = model._binary_min_domain
        if type(source) is IntVar and (cutoff is None or upper + 1 < cutoff):
            upper = model._structure_facts.abs_upper(source, upper)
        if lower == upper:
            return model.as_int(lower)
        out = model.int(model._reserve_name(None), lower, upper)
        if lo >= 0 or hi <= 0:
            definition = model._compile_pb_compare(
                PBExpr.from_item(out), "==", expr if lo >= 0 else -expr
            )
        elif isinstance(source, IntVar) and not source._binary_primary and not out._binary_primary:
            # |x| >= k iff x >= k or x <= -k.
            clauses = []
            for k in range(1, out.ub + 1):
                y = out >= k
                matches = []
                if k <= source.ub:
                    matches.append(source >= k)
                if -k >= source.lb:
                    matches.append(source <= -k)
                clauses.extend(Clause(model, [~x, y]) for x in matches)
                clauses.append(Clause(model, [~y, *matches]))
            definition = ClauseGroup(model, clauses)
        else:
            sign = source >= 0 if isinstance(source, IntVar) else model.fresh_internal_bool()
            parts = [] if isinstance(source, IntVar) else [(expr >= 0).iff(sign)]
            parts.extend([(out == expr).only_if(sign), (out == -expr).only_if(~sign)])
            definition = ClauseGroup(
                model,
                [
                    clause
                    for part in parts
                    for clause in (
                        part.clauses() if isinstance(part, PBConstraint) else part
                    )._enforcement_rows()
                ],
            )
        out._register_value_definition(definition)
        return out

    return _named(model._operation_cache.get_or_create((absolute, key), build), name)

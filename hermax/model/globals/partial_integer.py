"""Total values and definedness for partial integer functions."""

from itertools import product
from operator import eq, ge, gt, le, lt, ne

from ..compilation.circuit import ExactCircuit
from ..expressions import (
    Clause,
    ClauseGroup,
    PBExpr,
    _BooleanComposition,
    _deferred_constant_constraint,
    _ensure_model,
)
from ..variables import IntVar, _selected_bounds
from .common import _flatten, _group, _integer_items, _defer_global, _post_selected_bounds
from .table import table
from ..compilation.presolve.native_metadata import GlobalFacts


_DIVISOR_CASE_LIMIT = 16


def supports_divisor_domain(lower, upper):
    return lower <= upper and upper - lower + 1 - int(lower <= 0 <= upper) <= _DIVISOR_CASE_LIMIT


class PartialInt:
    """A partial integer with a total value and a Boolean definedness literal.

    Comparisons are false when the value is undefined, including inequality.
    For arithmetic or objectives, explicitly enforce ``defined`` and use
    ``value``. The total value is zero on undefined inputs.
    """

    def __init__(self, model, defined, realize, *, equal=None, compare=None):
        self._equal = equal
        self._specialize = compare
        self._model = model
        self.defined = defined
        self._realize = realize
        self._value = None

    @property
    def value(self):
        if self._value is None:
            self._value = self._realize()
        return self._value

    def value_or(self, default: int) -> IntVar:
        """Return a total integer, using the given constant on undefined inputs."""
        if type(default) is not int:
            raise TypeError("value_or() expects an integer constant.")
        model = self._model
        if self.defined is model._const_lits.get(False):
            return model.as_int(default)
        if default == 0 or self.defined is model._const_lits.get(True):
            return self.value
        return _defined_value(
            model,
            model._get_bool_constant_literal(True),
            (
                (self.defined, self.value),
                (~self.defined, model.as_int(default)),
            ),
        )

    def __bool__(self):
        raise TypeError("Compare the partial integer explicitly or use .defined.")

    def _compare(self, comparison, rhs):
        _ensure_model(self._model, rhs)
        model = self._model
        if self.defined is model._const_lits.get(False):
            return _deferred_constant_constraint(model, False)
        if isinstance(rhs, PartialInt):
            return _group(model, (self.defined, rhs.defined, comparison(self.value, rhs.value)))
        if comparison is eq and self._equal is not None:
            relation = self._equal(rhs)
            if relation is not NotImplemented:
                return relation
        if self._specialize is not None:
            relation = self._specialize(comparison, rhs)
            if relation is not NotImplemented:
                return relation
        return _group(model, (self.defined, comparison(self.value, rhs)))

    def __eq__(self, rhs):
        return self._compare(eq, rhs)

    def __ne__(self, rhs):
        return self._compare(ne, rhs)

    def __lt__(self, rhs):
        return self._compare(lt, rhs)

    def __le__(self, rhs):
        return self._compare(le, rhs)

    def __gt__(self, rhs):
        return self._compare(gt, rhs)

    def __ge__(self, rhs):
        return self._compare(ge, rhs)


def _defined_value(model, defined, cases):
    cases = tuple(cases)
    if not cases:
        return model.as_int(0)
    total = defined is model._const_lits.get(True)
    lo = min(value.lb for _, value in cases)
    hi = max(value.ub for _, value in cases)
    if not total:
        lo, hi = min(lo, 0), max(hi, 0)
    if lo == hi:
        return model.as_int(lo)
    if len(cases) == 1 and total:
        return cases[0][1]
    out = model.int(model._reserve_name(None), lo, hi)
    # These are total, unconditional value definitions. Keep their guarded
    # equalities symbolic so consumers can narrow out before allocating it.
    for guard, value in cases:
        model.__iand__((PBExpr.from_item(out) == value).only_if(guard))
    if not total:
        model.__iand__((PBExpr.from_item(out) == 0).only_if(~defined))
    _post_selected_bounds(model, [value for _, value in cases] + [0] * (not total), out)
    return out


def _quotient_comparison(model, x, y, defined, op, k):
    """Compare trunc(x/y) to a constant without enumerating the divisors."""
    limit = max(abs(x.lb), abs(x.ub))
    if abs(k) > limit:
        return defined if op(0, k) else _deferred_constant_constraint(model, False)

    # For y > 0, q >= t means x >= t*y if t > 0, else x > (t-1)*y.
    # A negative divisor reverses the inequality. q < t uses its complement.
    def threshold(t, lower):
        factor = t if t > 0 else t - 1
        bound = y if factor == 1 else factor * y
        if lower:
            positive, negative = (ge, le) if t > 0 else (gt, lt)
        else:
            positive, negative = (lt, gt) if t > 0 else (le, ge)
        if y.lb >= 0:
            return [positive(x, bound)]
        if y.ub <= 0:
            return [negative(x, bound)]
        sign = y > 0
        return [positive(x, bound).only_if(sign), negative(x, bound).only_if(~sign)]

    if op in (ge, gt):
        parts = threshold(k if op is ge else k + 1, lower=True)
    elif op in (lt, le):
        parts = threshold(k if op is lt else k + 1, lower=False)
    else:
        parts = threshold(k, lower=True) + threshold(k + 1, lower=False)
        if op is ne:
            # Complement equality before adding definedness. Undefined != k is false.
            parts = [~_group(model, parts)]
    if y.lb <= 0 <= y.ub:
        parts.append(defined)
    return _group(model, parts)


def variable_trunc(model, dividend, divisor, *, remainder):
    source, divisor = _integer_items(model, (dividend, divisor))
    limit = max(abs(source.lb), abs(source.ub))
    lo, hi = max(-limit, divisor.lb), min(limit, divisor.ub)
    wide = not supports_divisor_domain(divisor.lb, divisor.ub)
    can_materialize = lo > hi or supports_divisor_domain(lo, hi)
    if remainder and not can_materialize:
        raise NotImplementedError(
            f"Modulo supports up to {_DIVISOR_CASE_LIMIT} nonzero divisors within the dividend magnitude."
        )
    if divisor.lb == divisor.ub == 0:
        defined = model._get_bool_constant_literal(False)
    elif divisor.lb > 0 or divisor.ub < 0:
        defined = model._get_bool_constant_literal(True)
    else:
        defined = ~(divisor == 0)
    operation = model.trunc_mod if remainder else model.trunc_div

    def cases():
        # Both outer intervals have quotient zero and remainder x.
        if divisor.lb < -limit:
            yield divisor < -limit, source if remainder else model.as_int(0)
        if divisor.ub > limit:
            yield divisor > limit, source if remainder else model.as_int(0)
        for d in range(lo, hi + 1):
            if d:
                yield divisor == d, operation(source, d)

    def realize():
        if not can_materialize:
            raise NotImplementedError(
                f"Materializing a quotient supports up to {_DIVISOR_CASE_LIMIT} nonzero divisors "
                "within the dividend magnitude. Compare the quotient to a constant instead."
            )
        return _defined_value(model, defined, cases())

    if wide:

        def compare(op, rhs):
            if type(rhs) is not int:
                return NotImplemented
            return _quotient_comparison(model, source, divisor, defined, op, rhs)

        return PartialInt(model, defined, realize, compare=None if remainder else compare)

    def equal(rhs):
        if type(rhs) is not int:
            return NotImplemented
        if not remainder:
            # Invert truncation for each candidate rather than constructing
            # a complete quotient. The zero interval straddles both signs.
            feasible, parts = [], []
            for d in range(divisor.lb, divisor.ub + 1):
                if not d:
                    continue
                q = rhs if d > 0 else -rhs
                step = abs(d)
                lo = q * step - (step - 1 if q <= 0 else 0)
                hi = q * step + (step - 1 if q >= 0 else 0)
                if hi < source.lb or source.ub < lo:
                    continue
                feasible.append(d)
                if lo > source.lb or hi < source.ub:
                    parts.append(source.in_range(lo, hi).only_if(divisor == d))
            # Binary case selectors also give reverse support when the
            # dividend rules out all but one quotient interval.
            domain = (
                Clause(model, [divisor == d for d in feasible])
                if divisor._binary_primary
                else divisor.is_in(feasible)
            )
            return _group(model, [domain, *parts])

        # r has the dividend's sign and |r| < |d|. Use the existing
        # constant-modulo cache for both signs of each feasible divisor.
        magnitude = abs(rhs)
        parts = [divisor.forbid_interval(-magnitude, magnitude)]
        if rhs:
            parts.append(source >= rhs if rhs > 0 else source <= rhs)
        for d in range(divisor.lb, divisor.ub + 1):
            if abs(d) > magnitude:
                parts.append((operation(source, abs(d)) == rhs).only_if(divisor == d))
        return _group(model, parts)

    return PartialInt(model, defined, realize, equal=equal)


def nd_element(model, array, indices):
    indices = _integer_items(model, indices)
    if not indices:
        raise ValueError("Element needs at least one index.")

    def normalize(level, depth):
        if depth == len(indices):
            (value,) = _integer_items(model, (level,))
            return (), value, value.lb == value.ub
        members = tuple(level)
        if not members:
            raise ValueError("Element array dimensions must be nonempty.")
        children = [normalize(item, depth + 1) for item in members]
        shape = children[0][0]
        if any(other_shape != shape for other_shape, _, _ in children):
            raise ValueError("Element array must be rectangular.")
        items = tuple(item for _, item, _ in children)
        return (len(members), *shape), items, all(fixed for _, _, fixed in children)

    shape, array, fixed = normalize(array, 0)
    # Repeated coordinates must agree, even on axes of different lengths.
    axes = {}
    unique = []
    sizes = []
    positions = []
    for index, size in zip(indices, shape):
        if id(index) not in axes:
            axes[id(index)] = len(sizes)
            unique.append(index)
            sizes.append(size)
        pos = axes[id(index)]
        sizes[pos] = min(sizes[pos], size)
        positions.append(pos)
    indices = tuple(unique)

    def entry_at(coordinates):
        entry = array
        for pos in positions:
            entry = entry[coordinates[pos]]
        return entry

    ranges = [
        range(max(0, index.lb), min(index.ub, size - 1) + 1) for index, size in zip(indices, sizes)
    ]
    if not all(ranges):
        return PartialInt(model, model._get_bool_constant_literal(False), lambda: model.as_int(0))
    guards = [
        index.in_range(0, size - 1)
        for index, size in zip(indices, sizes)
        if index.lb < 0 or size <= index.ub
    ]
    with ExactCircuit(model, shared=True) as circuit:
        defined = True
        for guard in guards:
            defined = circuit.and2(defined, guard)
    if isinstance(defined, bool):
        defined = model._get_bool_constant_literal(defined)

    def realize():
        # Intern identical slices bottom up. IDs are local to each layer.
        layers = [{} for _ in indices]
        entries = {}

        def visit(coords):
            depth = len(coords)
            if depth == len(indices):
                entry = entry_at(coords)
                entries[id(entry)] = entry
                return id(entry)
            children = tuple(visit((*coords, v)) for v in ranges[depth])
            layer = layers[depth]
            return layer.setdefault(children, len(layer))

        root = visit(())
        incoming = {root: [True]}
        with ExactCircuit(model, shared=True) as circuit:
            for index, bounds, layer in zip(indices, ranges, layers):
                following = {}
                selectors = {}
                for children, node in layer.items():
                    prefix = circuit.or_many(incoming[node])
                    groups = {}
                    for v, child in zip(bounds, children):
                        groups.setdefault(child, []).append(v)
                    for child, labels in groups.items():
                        if len(labels) == index.ub - index.lb + 1:
                            match = True
                        else:
                            for v in labels:
                                if v not in selectors:
                                    selectors[v] = index == v
                            match = (
                                selectors[labels[0]]
                                if len(labels) == 1
                                else circuit.or_many(selectors[v] for v in labels)
                            )
                        following.setdefault(child, []).append(circuit.and2(prefix, match))
                incoming = following
            cases = []
            for key, signals in incoming.items():
                guard = signals[0] if len(signals) == 1 else circuit.or_many(signals)
                if guard is not False:
                    cases.append((defined if guard is True else guard, entries[key]))
        return _defined_value(model, defined, cases)

    def equal(rhs):
        if type(rhs) is int:
            rhs = model.as_int(rhs)
        if not isinstance(rhs, IntVar):
            return NotImplemented

        if not fixed:
            # One selected entry must match. A disabled lookup needs no
            # unconditional equality or extra integer for the selected value.
            (index,) = indices

            entries = tuple((i, entry_at((i,))) for i in ranges[0])
            rows = (
                PBExpr.from_item(index) >= ranges[0].start,
                PBExpr.from_item(index) < ranges[0].stop,
                PBExpr.from_item(rhs) >= min(v.lb for _, v in entries),
                PBExpr.from_item(rhs) <= max(v.ub for _, v in entries),
            )
            relations = ()
            if (
                sum(
                    min(v.ub, rhs.ub) - max(v.lb, rhs.lb) + 1
                    for _, v in entries
                    if v.lb <= rhs.ub and rhs.lb <= v.ub
                )
                <= 256
            ):
                relations = (
                    (
                        (index, rhs),
                        tuple(
                            (i, k)
                            for i, v in entries
                            for k in range(max(v.lb, rhs.lb), min(v.ub, rhs.ub) + 1)
                        ),
                    ),
                )

            def relation():
                base = _group(
                    model, [defined, *((v == rhs).only_if(index == i) for i, v in entries)]
                )

                bounds = ClauseGroup(
                    model, _selected_bounds(model, [v for _, v in entries], "==", rhs)
                )
                return _BooleanComposition(
                    model,
                    lambda: _flatten(model, [base, bounds]),
                    lambda: _flatten(model, [~base]),
                    iff_builder=lambda flag: _flatten(
                        model, [base.iff(flag), bounds.only_if(flag)]
                    ),
                )

            return _defer_global(model, relation, facts=GlobalFacts(rows, relations))

        # A constant lookup is an extensional relation. The coordinate
        # columns themselves enforce definedness, including under negation.
        def rows():
            for coordinates in product(*ranges):
                yield (*coordinates, entry_at(coordinates).lb)

        return table(model, (*indices, rhs), rows(), supports=True)

    return PartialInt(model, defined, realize, equal=equal if fixed or len(indices) == 1 else None)

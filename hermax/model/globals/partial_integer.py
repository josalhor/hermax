"""Total values and definedness for partial integer functions."""
from itertools import product
from operator import eq, ge, gt, le, lt, ne

from .._circuit import ExactCircuit
from ..expressions import Clause, _deferred_constant_constraint, _ensure_model
from ..variables import IntVar
from .common import _group, _integer_items
from .table import table


_DIVISOR_CASE_LIMIT = 16


def supports_divisor_domain(lower, upper):
    return lower <= upper and upper - lower + 1 - int(lower <= 0 <= upper) <= _DIVISOR_CASE_LIMIT


class PartialInt:
    """A partial integer with a total value and a Boolean definedness literal.

    Comparisons are false when the value is undefined, including inequality.
    For arithmetic or objectives, explicitly enforce ``defined`` and use
    ``value``. The total value is zero on undefined inputs.
    """

    def __init__(self, model, defined, realize, *, equal=None):
        self._equal = equal
        self._model = model
        self.defined = defined
        self._realize = realize
        self._value = None

    @property
    def value(self):
        if self._value is None:
            self._value = self._realize()
        return self._value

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
    parts = [(out == value).only_if(guard) for guard, value in cases]
    if not total:
        parts.append((out == 0).only_if(~defined))
    out._register_value_definition(_group(model, parts))
    return out


def variable_trunc(model, dividend, divisor, *, remainder):
    if not supports_divisor_domain(divisor.lb, divisor.ub):
        raise NotImplementedError(
            f"Native division and modulo support up to {_DIVISOR_CASE_LIMIT} nonzero divisor values."
        )
    source, divisor = _integer_items(model, (dividend, divisor))
    if divisor.lb == divisor.ub == 0:
        defined = model._get_bool_constant_literal(False)
    elif divisor.lb > 0 or divisor.ub < 0:
        defined = model._get_bool_constant_literal(True)
    else:
        defined = ~(divisor == 0)
    operation = model.trunc_mod if remainder else model.trunc_div

    def realize():
        return _defined_value(
            model,
            defined,
            (
                (divisor == value, operation(source, value))
                for value in range(divisor.lb, divisor.ub + 1)
                if value
            ),
        )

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
            domain = (Clause(model, [divisor == d for d in feasible])
                      if divisor._binary_primary else divisor.is_in(feasible))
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

    fixed = True

    def normalize(level, depth):
        nonlocal fixed
        if depth == len(indices):
            (value,) = _integer_items(model, (level,))
            fixed &= value.lb == value.ub
            return (), value
        members = tuple(level)
        if not members:
            raise ValueError("Element array dimensions must be nonempty.")
        children = [normalize(item, depth + 1) for item in members]
        shape = children[0][0]
        if any(other_shape != shape for other_shape, _ in children):
            raise ValueError("Element array must be rectangular.")
        return (len(members), *shape), tuple(item for _, item in children)

    shape, array = normalize(array, 0)
    ranges = [
        range(max(0, index.lb), min(index.ub, size - 1) + 1) for index, size in zip(indices, shape)
    ]
    if not all(ranges):
        return PartialInt(model, model._get_bool_constant_literal(False), lambda: model.as_int(0))
    guards = [
        index.in_range(0, size - 1)
        for index, size in zip(indices, shape)
        if index.lb < 0 or size <= index.ub
    ]
    with ExactCircuit(model, shared=True) as circuit:
        defined = True
        for guard in guards:
            defined = circuit.and2(defined, guard)
    if isinstance(defined, bool):
        defined = model._get_bool_constant_literal(defined)

    def realize():
        cases = []
        with ExactCircuit(model, shared=True) as circuit:
            choices = [
                [(value, index == value) for value in bounds]
                for index, bounds in zip(indices, ranges)
            ]
            for coordinates in product(*choices):
                entry, guard = array, True
                for value, signal in coordinates:
                    entry = entry[value]
                    guard = circuit.and2(guard, signal)
                if guard is not False:
                    cases.append(
                        (model._get_bool_constant_literal(True) if guard is True else guard, entry)
                    )
        return _defined_value(model, defined, cases)

    def equal(rhs):
        if type(rhs) is int:
            rhs = model.as_int(rhs)
        if not isinstance(rhs, IntVar):
            return NotImplemented

        if not fixed:
            # One selected entry must match. A disabled lookup needs no
            # unconditional equality or extra integer for the selected value.
            index, = indices
            return _group(model, [defined, *(
                (array[i] == rhs).only_if(index == i) for i in ranges[0]
            )])

        # A constant lookup is an extensional relation. The coordinate
        # columns themselves enforce definedness, including under negation.
        def rows():
            for coordinates in product(*ranges):
                entry = array
                for index in coordinates:
                    entry = entry[index]
                yield (*coordinates, entry.lb)

        return table(model, (*indices, rhs), rows(), supports=True)

    return PartialInt(model, defined, realize, equal=equal if fixed or len(indices) == 1 else None)

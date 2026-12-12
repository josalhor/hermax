"""Total values and definedness for partial integer functions."""
from itertools import product
from operator import eq, ge, gt, le, lt, ne

from ._circuit import ExactCircuit
from ._globals import _group, _integer_items
from .expressions import _deferred_constant_constraint


_DIVISOR_CASE_LIMIT = 16


def supports_divisor_domain(lower, upper):
    return lower <= upper and upper - lower + 1 - int(lower <= 0 <= upper) <= _DIVISOR_CASE_LIMIT


class PartialInt:
    """A partial integer with a total value and a Boolean definedness literal.

    Comparisons are false when the value is undefined, including inequality.
    For arithmetic or objectives, explicitly enforce ``defined`` and use
    ``value``. The total value is zero on undefined inputs.
    """

    def __init__(self, model, defined, realize):
        self._model = model
        self.defined = defined
        self._realize = realize
        self._value = None

    @property
    def value(self):
        if self._value is None:
            self._value = self._realize()
        return self._value

    def _compare(self, comparison, rhs):
        model = self._model
        if self.defined is model._const_lits.get(False):
            return _deferred_constant_constraint(model, False)
        if isinstance(rhs, PartialInt):
            return _group(model, (self.defined, rhs.defined, comparison(self.value, rhs.value)))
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

    return PartialInt(model, defined, realize)


def nd_element(model, array, indices):
    indices = _integer_items(model, indices)
    if not indices:
        raise ValueError("Element needs at least one index.")

    def normalize(level, depth):
        if depth == len(indices):
            (value,) = _integer_items(model, (level,))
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

    return PartialInt(model, defined, realize)

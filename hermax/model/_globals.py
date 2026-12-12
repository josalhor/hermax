"""Compact SAT encodings for finite-domain global constraints."""
from itertools import product
from numbers import Integral
from .expressions import (
    Clause, ClauseGroup, DeferredClauseGroup, Literal, PBExpr,
    _BooleanComposition, _ensure_model, sum_expr,
)
from .variables import IntVar, _integer_runs
from ._circuit import ExactCircuit


def _items(model, items):
    items = tuple(items)
    if any(not isinstance(x, IntVar) for x in items):
        raise TypeError('Global constraints require IntVar items.')
    if any(x._model is not model for x in items):
        raise ValueError('Variables belong to different models.')
    return items


def _flatten(model, parts):
    clauses, amo, eo = [], [], []
    for part in parts:
        group = model._as_clausegroup(part)
        while isinstance(group, DeferredClauseGroup):
            group = group._realize()
        clauses.extend(group._clauses)
        amo.extend(group._copy_groups(group._amo_groups))
        eo.extend(group._copy_groups(group._eo_groups))
    return ClauseGroup._from_dimacs_trusted(model, clauses, amo_groups=amo, eo_groups=eo)


def _defined(model, formula):
    if isinstance(formula, Literal):
        return formula
    if isinstance(formula, Clause):
        return _or_indicator(model, formula.literals)
    flag = model.bool()
    model._register_literal_definition(
        flag, formula.iff(flag) if hasattr(formula, "iff")
        else model._as_clausegroup(formula).iff(flag))
    return flag


def _group(model, parts):
    parts = tuple(parts)
    def negative():
        flags = [_defined(model, part) for part in parts]
        return _flatten(model, [Clause(model, [~flag for flag in flags])])
    return _BooleanComposition(model, lambda: _flatten(model, parts), negative)


def _or_indicator(model, literals):
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.or_many(literals)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _and_indicator(model, left, right):
    with ExactCircuit(model, shared=True) as circuit:
        result = circuit.and2(left,right)
    return model._get_bool_constant_literal(result) if isinstance(result, bool) else result


def _and_matching_labels(model, shared, matches):
    if len(matches) == 1:
        return _and_indicator(model, shared, matches[0])
    # Repeated inputs can make the shared signal itself one of the matches.
    opposite = ~shared
    remaining = []
    for match in matches:
        if match is shared:
            return shared
        if match is not opposite:
            remaining.append(match)
    return _and_indicator(model, shared, _or_indicator(model, remaining))


def _excluded(model, x, values):
    return _or_indicator(model, [x == value for value in values if x.lb <= value <= x.ub])


def _integer_items(model, items):
    return tuple(model.as_int(int(x) if isinstance(x, Integral) else x) for x in items)


def count_equal(model, items, value):
    target, = _integer_items(model, (value,))
    terms = []
    for item in _integer_items(model, items):
        if item is target:
            terms.append(1)
        elif item.ub < target.lb or target.ub < item.lb:
            continue
        elif target.lb == target.ub:
            terms.append(1 if item.lb == item.ub else item == target.lb)
        elif item.lb == item.ub:
            terms.append(target == item.lb)
        else:
            terms.append(_defined(model, item == target))
    return sum_expr(terms, PBExpr(model, []))


def _values(values):
    values = tuple(values)
    if any(isinstance(v, bool) or not isinstance(v, Integral) for v in values):
        raise TypeError("Expected integer values.")
    return sorted(set(map(int, values)))


def among(model, items, values, *, backend):
    if backend not in ("auto", "threshold", "indicator"):
        raise ValueError("Unknown among backend.")
    runs = _integer_runs(_values(values))
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        for item in _integer_items(model, items):
            clipped = [(max(lo, item.lb), min(hi, item.ub)) for lo, hi in runs
                       if lo <= item.ub and item.lb <= hi]
            if not clipped:
                continue
            if clipped == [(item.lb, item.ub)]:
                terms.append(1)
            elif backend == "threshold":
                steps = {key: value for lo, hi in clipped for key, value in ((lo, 1), (hi + 1, 0))}
                terms.append(item.piecewise(base_value=0, steps=steps))
            else:
                terms.append(circuit.or_many(item.in_range(lo, hi) for lo, hi in clipped))
    return sum_expr((int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, []))


def gcc(model, items, values, occurrences, *, closed):
    items = _integer_items(model, items)
    values = tuple(values)
    domain = _values(values)
    occurrences = _integer_items(model, occurrences)
    if len(occurrences) != len(values) or len(domain) != len(values):
        raise ValueError("GCC requires distinct values and one occurrence per value.")
    size = len(items)
    if any(count.ub < 0 or count.lb > size for count in occurrences):
        return _group(model, [False])
    if closed and not (sum(max(0, count.lb) for count in occurrences) <= size
                       <= sum(min(size, count.ub) for count in occurrences)):
        return _group(model, [False])
    parts = [count_equal(model, items, value) == count for value, count in zip(values, occurrences)]
    if closed:
        parts.extend(item.is_in(domain) for item in items)
    return _group(model, parts)


def nvalue(model, items, excluded):
    items = _integer_items(model, items)
    excluded = set(_values(excluded))
    count = len(items)
    max_enumeration = max(1, count * (count - 1) // 2)
    terms = []
    with ExactCircuit(model, shared=True) as circuit:
        if sum(item.ub - item.lb + 1 for item in items) <= max_enumeration:
            columns = {}
            for item in items:
                for value in range(item.lb, item.ub + 1):
                    if value not in excluded:
                        columns.setdefault(value, []).append(True if item.lb == item.ub else item == value)
            terms.extend(circuit.or_many(column) for column in columns.values())
        else:
            seen = set()
            distinct = []
            for item in items:
                if id(item) in seen:
                    continue
                seen.add(id(item))
                matches = [item == value for value in excluded if item.lb <= value <= item.ub]
                matches.extend(_defined(model, item == other) for other in distinct
                               if other.lb <= item.ub and item.lb <= other.ub)
                appeared = circuit.or_many(matches)
                terms.append(not appeared if isinstance(appeared, bool) else ~appeared)
                distinct.append(item)
    return sum_expr((int(term) if isinstance(term, bool) else term for term in terms), PBExpr(model, []))


def reservoir(model, times, demands, minimum, maximum, presence):
    from ._cumulative import _order_indicator

    times = _integer_items(model, times)
    demands = tuple(demands)
    if any(not isinstance(value, Integral) for value in (*demands, minimum, maximum)):
        raise TypeError("Reservoir demands and bounds must be integer constants.")
    if not minimum <= 0 <= maximum:
        raise ValueError("Reservoir bounds must include the initial level of zero.")
    presence = (True,) * len(times) if presence is None else tuple(presence)
    _boolean_inputs(model, presence)
    if len(times) != len(demands) or len(times) != len(presence):
        raise ValueError("Reservoir requires one demand and presence flag per event.")
    events = [(time, int(demand), present)
              for time, demand, present in zip(times, demands, presence) if demand and present is not False]
    if not events:
        return _group(model, ())

    def bounds(level):
        return level >= int(minimum), level <= int(maximum)

    if all(d > 0 for _, d, _ in events) or all(d < 0 for _, d, _ in events):
        level = sum_expr((d * present for _, d, present in events), PBExpr(model, []))
        return _group(model, bounds(level))

    earliest = min(time.lb for time, _, _ in events)
    latest = max(time.ub for time, _, _ in events)
    parts = []
    with ExactCircuit(model, shared=True) as circuit:
        if latest - earliest + 1 <= len(events):
            for t in range(earliest, latest + 1):
                level = sum_expr((d * circuit.and2(present, time <= t)
                                  for time, d, present in events), PBExpr(model, []))
                parts.extend(bounds(level))
        else:
            checkpoints = {id(time): time for time, _, _ in events}
            for checkpoint in checkpoints.values():
                level = sum_expr((d * circuit.and2(present, _order_indicator(model, time, checkpoint))
                                  for time, d, present in events), PBExpr(model, []))
                parts.extend(bounds(level))
    return _group(model, parts)


def inverse(model, forward, reverse):
    forward = _integer_items(model, forward)
    reverse = _integer_items(model, reverse)
    if len(forward) != len(reverse):
        raise ValueError("Inverse arrays must have the same length.")
    size = len(forward)
    parts = []
    for sources, targets in ((forward, reverse), (reverse, forward)):
        for i, source in enumerate(sources):
            lo, hi = max(0, source.lb), min(size - 1, source.ub)
            if lo > hi:
                return _group(model, [False])
            if source.lb < lo:
                parts.append(source >= lo)
            if source.ub > hi:
                parts.append(source <= hi)
            for j in range(lo, hi + 1):
                chosen = source == j
                target = targets[j]
                parts.append(Clause(model, [~chosen, target == i])
                             if target.lb <= i <= target.ub else ~chosen)
    return _group(model, parts)


def parity(model, literals):
    literals = tuple(literals)
    _boolean_inputs(model, literals)
    with ExactCircuit(model, shared=True) as circuit:
        flip, inputs = circuit.parity_inputs(literals)
        if len(inputs) > 3:
            inputs = [circuit.xor_many(inputs[:-1]), inputs[-1]]
    def build(odd):
        return ClauseGroup._from_dimacs_trusted(model, (
            tuple(-model._lit_to_dimacs(lit) if value else model._lit_to_dimacs(lit)
                  for lit, value in zip(inputs, assignment))
            for assignment in product((False, True), repeat=len(inputs))
            if ((sum(assignment) % 2 == 1) ^ flip) != odd
        ))
    return _BooleanComposition(model, lambda: build(True), lambda: build(False))


def _boolean_inputs(model, inputs):
    if any(not isinstance(value, (Literal, bool)) for value in inputs):
        raise TypeError("Expected Boolean literals or constants.")
    _ensure_model(model, *inputs)


def if_then_else(model, condition, if_true, if_false):
    _boolean_inputs(model, (condition, if_true, if_false))
    def negate(x):
        return not x if isinstance(x, bool) else ~x
    def build(positive):
        then = if_true if positive else negate(if_true)
        otherwise = if_false if positive else negate(if_false)
        rows = []
        if then is otherwise:
            clauses = ((then,),)
        else:
            clauses = ((negate(condition), then), (condition, otherwise))
        for operands in clauses:
            dims = {model._lit_to_dimacs(x) for x in operands if not isinstance(x, bool)}
            if any(x is True for x in operands) or any(-dim in dims for dim in dims):
                continue
            rows.append(tuple(sorted(dims)))
        return ClauseGroup._from_dimacs_trusted(model, rows)
    return _BooleanComposition(model, lambda: build(True), lambda: build(False))


def all_different_except(model, items, excluded=(0,)):
    items = _items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError('Excluded values must be integers.')
    excluded = set(map(int, excluded))
    parts = []
    if any(x._binary_primary for x in items) or sum(x.ub-x.lb+1 for x in items) > 4*len(items)**2:
        for i, x in enumerate(items[:-1]):
            excluded_x = _excluded(model, x, excluded)
            for y in items[i+1:]:
                # Equal pairs are allowed only at an excluded value.
                parts.append((x != y).only_if(~excluded_x))
    else:
        columns = {}
        for x in items:
            for value in range(x.lb, x.ub+1):
                if value not in excluded:
                    columns.setdefault(value, []).append(x)
        parts.extend(sum(x == v for x in owners) <= 1 for v, owners in columns.items() if len(owners)>1)
    return _group(model, parts)


def precedence(model, items, values):
    items = _items(model, items)
    values = tuple(values)
    if any(not isinstance(v, Integral) for v in values):
        raise TypeError('Precedence values must be integers.')

    values = tuple(map(int, values))
    parts = []
    last = len(items) - 1
    for a, b in zip(values, values[1:]):
        seen = None
        for i, x in enumerate(items):
            if x.lb <= b <= x.ub:
                match = x == b
                parts.append(~match if seen is None else match.implies(seen))
            if i < last and x.lb <= a <= x.ub:
                match = x == a
                seen = match if seen is None else _or_indicator(model, [seen, match])
    return _group(model, parts)


def regular(model, items, transitions, start, accepting):
    items = _items(model, items)
    accepting = set(accepting)
    outgoing = {}
    for source, value, target in transitions:
        if not isinstance(value, Integral):
            raise TypeError('Transition labels must be integers.')
        outgoing.setdefault(source, {}).setdefault(target, []).append(int(value))
    if not items:
        return _group(model, [start in accepting])
    frontier = {start}
    layers = []
    for x in items:
        layer = {}
        for source in frontier:
            edges = {
                target: tuple(value for value in labels if x.lb <= value <= x.ub)
                for target, labels in outgoing.get(source, {}).items()
            }
            layer[source] = {target: labels for target, labels in edges.items() if labels}
        layers.append(layer)
        frontier = {target for edges in layer.values() for target in edges}
        if not frontier:
            return _group(model, [False])

    viable = frontier & accepting
    for layer in reversed(layers):
        for source, edges in layer.items():
            layer[source] = {target: labels for target, labels in edges.items() if target in viable}
        viable = {source for source, edges in layer.items() if edges}
        if not viable:
            return _group(model, [False])

    previous = {start: True}
    for x, layer in zip(items, layers):
        incoming = {}
        for source, prefix in previous.items():
            for target, labels in layer[source].items():
                matches = [x == value for value in labels]
                term = (_or_indicator(model, matches) if prefix is True
                        else _and_matching_labels(model, prefix, matches))
                incoming.setdefault(target, []).append(term)
        previous = {state: _or_indicator(model, terms)
                    for state, terms in incoming.items()}
    return _group(model, [Clause(model, [flag for state, flag in previous.items()
                                       if state in accepting])])


def mdd(model, items, transitions, start):
    items = _items(model, items)
    edges = {}
    for a,v,b in transitions:
        if not isinstance(v, Integral):
            raise TypeError('Transition labels must be integers.')
        if v in edges.setdefault(a, {}):
            raise ValueError('MDD transitions must be deterministic.')
        edges[a][int(v)] = b
    levels = {start:0}
    frontier = {start}
    for level in range(len(items)):
        nxt = set()
        for node in frontier:
            for child in edges.get(node, {}).values():
                if child in levels and levels[child] != level+1:
                    raise ValueError('MDD must be acyclic and layered.')
                levels[child] = level+1
                nxt.add(child)
        frontier = nxt
    if len(frontier) != 1 or any(edges.get(n) for n in frontier):
        raise ValueError('MDD requires one terminal at the final layer.')
    terminal = next(iter(frontier))
    if not items:
        return ClauseGroup(model, [])
    parts, signals = [], {}
    for node,level in sorted(levels.items(), key=lambda p:p[1], reverse=True):
        if node == terminal:
            continue
        item = items[level]
        by_child = {}
        for value,child in edges.get(node, {}).items():
            if item.lb <= value <= item.ub:
                by_child.setdefault(child, []).append(item == value)
        terms = []
        for child, matches in by_child.items():
            if child == terminal:
                terms.append(_or_indicator(model, matches))
            else:
                terms.append(_and_matching_labels(model, signals[child], matches))
        signals[node] = _or_indicator(model, terms)
    parts.append(signals[start])
    return _group(model, parts)


def all_equal_except(model, items, excluded=(0,)):
    items = _items(model, items)
    excluded = tuple(excluded)
    if any(not isinstance(v, Integral) for v in excluded):
        raise TypeError('Excluded values must be integers.')
    if len(items) < 2:
        return ClauseGroup(model, [])
    excluded_values = set(map(int, excluded))
    representative = model.int(model._reserve_name(None),
                               min(x.lb for x in items), max(x.ub for x in items))
    parts = []
    can_exclude = []
    for x in items:
        matches = [x == v for v in excluded_values if x.lb <= v <= x.ub]
        can_exclude.append(bool(matches))
        equal = x == representative
        if not matches:
            parts.append(equal)
            continue
        active = model.bool()
        parts.append(Clause(model, [active, *matches]))
        parts.append(equal.only_if(active))
    def negative():
        # A disagreement needs two distinct present values. Use value columns
        # when enumerating the domains costs less than visiting all pairs.
        if sum(x.ub - x.lb + 1 for x in items) <= len(items) * (len(items) - 1) // 2:
            columns = {}
            for x in items:
                for value in range(x.lb, x.ub + 1):
                    if value not in excluded_values:
                        columns.setdefault(value, []).append(x == value)
            if len(columns) < 2:
                return ClauseGroup(model, [Clause(model, [])])
            present = [_or_indicator(model, matches) for matches in columns.values()]
            return _flatten(model, [sum_expr(present) >= 2])

        witnesses = []
        included = [~_excluded(model, x, excluded_values) if possible else None
                    for x, possible in zip(items, can_exclude)]
        for i, x in enumerate(items):
            for j in range(i + 1, len(items)):
                different = _defined(model, x != items[j])
                left, right = included[i], included[j]
                if left is not None and right is not None:
                    different = _defined(model, left & right & different)
                elif left is not None or right is not None:
                    different = _and_indicator(model, left if left is not None else right, different)
                witnesses.append(different)
        return _flatten(model, [Clause(model, witnesses)])
    return _BooleanComposition(model, lambda: _flatten(model, parts), negative)

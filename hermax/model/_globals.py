"""Compact SAT encodings for finite-domain global constraints."""
from numbers import Integral
from .expressions import Clause, ClauseGroup, _BooleanComposition, DeferredClauseGroup, Literal, sum_expr
from .variables import IntVar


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
    if not literals:
        return model._get_bool_constant_literal(False)
    if len(literals) == 1:
        return literals[0]
    dims = tuple(sorted({model._lit_to_dimacs(literal) for literal in literals}))
    if len(dims) == 1:
        return literals[0]
    return model.canonical_internal_bool(
        ("global_or", dims),
        definition=lambda flag: Clause._from_dimacs_trusted(model, dims).iff(flag),
    )


def _and_indicator(model, left, right):
    a, b = model._lit_to_dimacs(left), model._lit_to_dimacs(right)
    if a == b:
        return left
    if a == -b:
        return model._get_bool_constant_literal(False)
    a, b = sorted((a, b))

    def definition(flag):
        out = flag.id
        return ClauseGroup._from_dimacs_trusted(
            model, ((-out, a), (-out, b), (out, -a, -b))
        )

    return model.canonical_internal_bool(("global_and", a, b), definition=definition)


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

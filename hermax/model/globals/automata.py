"""Precedence, regular languages and layered decision diagrams."""

from numbers import Integral

from ..expressions import Clause, ClauseGroup
from ..variables import _integer_runs
from .common import _and_indicator, _group, _integer_items, _or_indicator


def _matches(item, labels, repeated):
    # Consecutive labels to the same destination share one test.
    labels = sorted(set(labels))
    if repeated or (item._binary_primary and len(labels) < item.ub - item.lb + 1):
        # Repeated positions need identical equality signals for factoring.
        # Binary equality shares bit tests. Interior ranges need comparators.
        return [item == value for value in labels]
    return [item.in_range(lo, hi) for lo, hi in _integer_runs(labels)]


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


def precedence(model, items, values):
    items = _integer_items(model, items)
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
    items = _integer_items(model, items)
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

    repeated = len({id(x) for x in items}) != len(items)
    previous = {start: True}
    for x, layer in zip(items, layers):
        incoming = {}
        for source, prefix in previous.items():
            for target, labels in layer[source].items():
                matches = _matches(x, labels, repeated)
                term = (_or_indicator(model, matches) if prefix is True
                        else _and_matching_labels(model, prefix, matches))
                incoming.setdefault(target, []).append(term)
        previous = {state: _or_indicator(model, terms)
                    for state, terms in incoming.items()}
    return _group(model, [Clause(model, [flag for state, flag in previous.items()
                                       if state in accepting])])


def mdd(model, items, transitions, start):
    items = _integer_items(model, items)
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
    repeated = len({id(x) for x in items}) != len(items)
    parts, signals = [], {}
    for node,level in sorted(levels.items(), key=lambda p:p[1], reverse=True):
        if node == terminal:
            continue
        item = items[level]
        by_child = {}
        for value,child in edges.get(node, {}).items():
            if item.lb <= value <= item.ub:
                by_child.setdefault(child, []).append(value)
        terms = []
        for child, labels in by_child.items():
            matches = _matches(item, labels, repeated)
            if child == terminal:
                terms.append(_or_indicator(model, matches))
            else:
                terms.append(_and_matching_labels(model, signals[child], matches))
        signals[node] = _or_indicator(model, terms)
    parts.append(signals[start])
    return _group(model, parts)

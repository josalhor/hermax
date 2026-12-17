"""Precedence, regular languages and layered decision diagrams."""

from numbers import Integral

from hermax.internal.operation_cache import _Identity

from ..compilation.circuit import ExactCircuit
from ..expressions import Clause, ClauseGroup, _BooleanComposition
from ..variables import _integer_runs, IntVar
from .common import _group, _integer_items, _or_indicator, _physical_value, _defer_global
from ..compilation.presolve.native_metadata import GlobalFacts
from ..compilation.presolve.kernels import Language, Budget, Exhausted, live_layers


def _matches(item, labels, repeated):
    # Consecutive labels to the same destination share one test.
    labels = sorted(set(labels))
    if repeated or (item._binary_primary and len(labels) < item.ub - item.lb + 1):
        # Repeated positions need identical equality signals for factoring.
        # Binary equality shares bit tests. Interior ranges need comparators.
        return [item == value for value in labels]
    return [item.in_range(lo, hi) for lo, hi in _integer_runs(labels)]


def _and_matching_labels(circuit, shared, matches):
    if len(matches) == 1:
        return circuit.and2(shared, matches[0])
    # Repeated inputs can make the shared signal itself one of the matches.
    opposite = ~shared
    remaining = []
    for match in matches:
        if match is shared:
            return shared
        if match is not opposite:
            remaining.append(match)
    return circuit.and2(shared, circuit.or_many(remaining))


def precedence(model, items, values):
    items = _integer_items(model, items)
    values = tuple(values)
    if any(not isinstance(v, Integral) for v in values):
        raise TypeError("Precedence values must be integers.")

    values = tuple(map(int, values))

    facts = GlobalFacts()
    if items and len(set(values)) == len(values) and len(items) * len(values) <= 2048:
        # A rank state records how many first occurrences have happened.
        # Earlier labels and labels outside the ordering can repeat freely.
        if sum(x.ub - x.lb + 1 for x in items) <= 2048:
            alphabet = set(v for x in items for v in range(x.lb, x.ub + 1))
            if len(alphabet) * (len(values) + 1) <= 2048:
                ranks = {v: i for i, v in enumerate(values)}
                transitions = tuple(
                    (k, v, k + int(ranks.get(v) == k))
                    for k in range(len(values) + 1)
                    for v in sorted(alphabet)
                    if ranks.get(v, -1) <= k
                )
                facts = _automaton_facts(items, transitions, 0, set(range(len(values) + 1)))
        if not facts.relations:
            # For wide domains retain the native rank relaxation.
            relations = []
            for x, rank in zip(items, _precedence_ranks(items, values)):
                forbidden = set(values[rank:])
                if forbidden and x.ub - x.lb < 256:
                    relations.append(
                        ((x,), tuple((v,) for v in range(x.lb, x.ub + 1) if v not in forbidden))
                    )
            facts = GlobalFacts(relations=tuple(relations))
    return _defer_global(model, lambda: _lower_precedence(model, items, values), facts=facts)


def _precedence_ranks(items, values):
    distinct = len(set(values)) == len(values)
    reachable = []
    rank = 0
    for x in items:
        if rank < len(values) and x.lb <= values[rank] <= x.ub:
            rank += 1
        reachable.append(rank if distinct else len(values))
    return reachable


def _lower_precedence(model, items, values):
    items = tuple(map(_physical_value, items))
    parts = []
    # At most one new rank can appear per position. Repeated labels
    # retain the original pairwise interpretation.
    reachable = _precedence_ranks(items, values)

    for target, (a, b) in enumerate(zip(values, values[1:]), 2):
        seen = None
        pending = []
        for i, x in enumerate(items):
            if x.lb <= b <= x.ub:
                match = x == b
                if reachable[i] >= target:
                    for source in pending:
                        lit = source == a
                        seen = lit if seen is None else _or_indicator(model, [seen, lit])
                    pending.clear()
                    parts.append(~match if seen is None else match.implies(seen))
                else:
                    parts.append(~match)
            if x.lb == x.ub == a:
                break
            if reachable[i] >= target - 1 and x.lb <= a <= x.ub:
                pending.append(x)
    return _group(model, parts)


def _quotient(layers, boundary):
    """Merge equal labelled continuations and reverse the live graph."""
    classes = dict.fromkeys(boundary, 0)
    result = []
    for layer in reversed(layers):
        signatures = {}
        for src, label, dst in layer:
            if dst in classes:
                signatures.setdefault(src, set()).add((label, classes[dst]))
        if not signatures:
            return None
        # A label can lead to several classes in a nondeterministic automaton.
        ids = {}
        classes = {
            src: ids.setdefault(frozenset(edges), len(ids)) for src, edges in signatures.items()
        }
        result.append(
            [(child, label, parent) for edges, parent in ids.items() for label, child in edges]
        )
    return result


def _partition_mux(circuit, x, sources, previous):
    """Use a supported mux only for a complete partition into singleton labels."""
    if len(sources) < 2 or len(sources) != x.ub - x.lb + 1:
        return None
    branches = {}
    for src, labels in sources.items():
        if len(labels) != 1 or isinstance(previous[src], bool):
            return None
        branches[labels[0]] = previous[src]
    if len(branches) != len(sources):
        return None
    pairs = tuple((circuit._dim(x == v), circuit._dim(branches[v])) for v in sorted(branches))

    def rows(out):
        for selector, flag in pairs:
            yield -selector, -flag, out
            yield -selector, flag, -out
        # Propagate agreement even before the input selects a branch.
        yield (-out, *(flag for _, flag in pairs))
        yield (out, *(-flag for _, flag in pairs))

    return circuit.define(("regular_mux", pairs), rows)


class _RegularCircuit(ExactCircuit):
    """Private reachability gates. Only enforcement rows consume their IDs."""

    def __init__(self, model):
        super().__init__(model)
        self.gates = {}
        self.signals = {}
        self.emitted = set()

    def define(self, key, rows, *, complement=False):
        signal = self.signals.get(key)
        if signal is None:
            out = self.model.fresh_internal_bool()
            signal = ~out if complement else out
            self.signals[key] = signal
            self.gates[out.id] = tuple(rows(out.id))
        return ~signal if complement else signal

    def enforce(self, rows):
        rows = list(rows)
        pending = [lit for row in rows for lit in row]
        definitions = []
        seen = set()
        while pending:
            lit = pending.pop()
            if lit in seen or lit in self.emitted or abs(lit) not in self.gates:
                continue
            seen.add(lit)
            for row in self.gates[abs(lit)]:
                if -lit in row:
                    definitions.append(row)
                    pending.extend(child for child in row if child != -lit)
        if definitions:
            self.model.__iand__(ClauseGroup._from_dimacs_trusted(self.model, definitions))
            self.emitted.update(seen)
        return ClauseGroup._from_dimacs_trusted(self.model, rows)


def regular(model, items, transitions, start, accepting):
    items = _integer_items(model, items)
    transitions = tuple(tuple(row) for row in transitions)
    for _, value, _ in transitions:
        if not isinstance(value, Integral):
            raise TypeError("Transition labels must be integers.")
    transitions = frozenset(transitions)
    accepting = frozenset(accepting)
    facts = _automaton_facts(items, transitions, start, accepting)

    language = next((spec for _, spec in facts.relations if isinstance(spec, Language)), None)
    return _defer_global(
        model,
        lambda: _lower_regular(model, items, transitions, start, accepting, language),
        facts=facts,
    )


def _lower_regular(model, items, transitions, start, accepting, language=None):
    items = tuple(map(_physical_value, items))
    key = (regular, tuple(map(_Identity, items)), transitions, start, accepting)
    parts = model._operation_cache.get_or_create(
        key, lambda: _regular_roots(model, items, transitions, start, accepting, language)
    )
    circuit = _regular_circuit(model)
    if any(part is False for part in parts):
        return _group(model, [False])
    ids = tuple(circuit._dim(part) for part in parts)

    def equivalent(flag):
        guard = circuit._dim(flag)
        return circuit.enforce([*((-guard, lit) for lit in ids), (guard, *(-lit for lit in ids))])

    return _BooleanComposition(
        model,
        lambda: circuit.enforce((lit,) for lit in ids),
        lambda: circuit.enforce([tuple(-lit for lit in ids)]),
        iff_builder=equivalent,
    )


def _regular_circuit(model):
    return model._operation_cache.get_or_create(_RegularCircuit, lambda: _RegularCircuit(model))


def _regular_layers(items, transitions, start, tick=None):
    if tick is not None:
        tick(len(transitions))
    outgoing = {}
    for source, value, target in transitions:
        outgoing.setdefault(source, set()).add((int(value), target))
    frontier = {start}
    layers = []
    for x in items:
        if tick is not None:
            tick(1 + sum(len(outgoing.get(src, ())) for src in frontier))
        layer = [
            (src, label, dst)
            for src in frontier
            for label, dst in outgoing.get(src, ())
            if x.lb <= label <= x.ub
        ]
        if not layer:
            return None
        layers.append(layer)
        frontier = {dst for _, _, dst in layer}

    return layers, frontier


def _automaton_facts(items, transitions, start, accepting):
    """Bounded path projections; small languages become exact tuple tables."""

    if not items or not all(type(x) is IntVar and not x._is_view for x in items):
        return GlobalFacts()
    meter = Budget(20000)
    try:
        graph = _regular_layers(items, transitions, start, meter.tick)
        if graph is None:
            return GlobalFacts(relations=(((items[0],), ()),))
        layers, frontier = graph

        meter.tick(sum(map(len, layers)))
        supported = live_layers(layers, frontier & accepting)
        if supported is None:
            return GlobalFacts(relations=(((items[0],), ()),))
        if len(items) <= 16:
            paths = [(start, ())]
            for edges in supported:
                outgoing = {}
                for a, v, b in edges:
                    outgoing.setdefault(a, []).append((v, b))
                count = sum(len(outgoing.get(a, ())) for a, _ in paths)
                if count > 256 or count > meter.limit - meter.work:
                    break
                meter.tick(count)
                paths = [(b, p + (v,)) for a, p in paths for v, b in outgoing.get(a, ())]
            else:
                return GlobalFacts(relations=((items, tuple(sorted({p for _, p in paths}))),))
        return GlobalFacts(relations=((items, Language(supported, start, frozenset(accepting))),))
    except Exhausted:
        return GlobalFacts()


def _regular_roots(model, items, transitions, start, accepting, language=None):
    if not items:
        return () if start in accepting else (False,)
    if language is None:
        graph = _regular_layers(items, transitions, start)
        if graph is None:
            return (False,)
        layers, frontier = graph
    else:
        # Semantic facts already contain all live edges in the declared
        # domains. The physical domains only narrow. Reuse that graph and
        # trim any newly excluded labels; the two quotient passes below
        # remove dead prefixes and suffixes.
        layers = [
            tuple((a, v, b) for a, v, b in layer if x.lb <= v <= x.ub)
            for x, layer in zip(items, language.layers)
        ]
        frontier = {b for _, _, b in layers[-1]}

    # The first pass also trims dead ends. The second merges equal prefixes
    # and restores the original direction. Both boundaries now have ID zero.
    reverse = _quotient(layers, frontier & accepting)
    if reverse is None:
        return (False,)
    layers = _quotient(reverse, [0])
    repeated = len({id(x) for x in items}) != len(items)
    parts = []
    previous = {0: True}
    with _regular_circuit(model) as circuit:
        for x, layer in zip(items, layers):
            incoming = {}
            for src, label, dst in layer:
                incoming.setdefault(dst, {}).setdefault(src, []).append(label)
            current = {}
            for dst, sources in incoming.items():
                if not repeated:
                    mux = _partition_mux(circuit, x, sources, previous)
                    if mux is not None:
                        current[dst] = mux
                        continue
                terms = []
                for src, labels in sources.items():
                    prefix = previous[src]
                    if len(labels) == x.ub - x.lb + 1:
                        terms.append(prefix)
                        continue
                    matches = _matches(x, labels, repeated)
                    if repeated and not isinstance(prefix, bool):
                        terms.append(_and_matching_labels(circuit, prefix, matches))
                    else:
                        terms.append(circuit.and2(prefix, circuit.or_many(matches)))
                current[dst] = circuit.or_many(terms)
            # Every accepting path crosses this one state. Keep shared-prefix
            # factoring across the boundary when the same input occurs again.
            if len(current) == 1 and not repeated:
                if current[0] is not True:
                    parts.append(current[0])
                previous = {0: True}
            else:
                previous = current
    if previous[0] is not True:
        parts.append(previous[0])
    return tuple(parts)


def mdd(model, items, transitions, start):
    items = _integer_items(model, items)
    edges = {}
    for a, v, b in transitions:
        if not isinstance(v, Integral):
            raise TypeError("Transition labels must be integers.")
        if v in edges.setdefault(a, {}):
            raise ValueError("MDD transitions must be deterministic.")
        edges[a][int(v)] = b
    levels = {start: 0}
    frontier = {start}
    for level in range(len(items)):
        nxt = set()
        for node in frontier:
            for child in edges.get(node, {}).values():
                if child in levels and levels[child] != level + 1:
                    raise ValueError("MDD must be acyclic and layered.")
                levels[child] = level + 1
                nxt.add(child)
        frontier = nxt
    if len(frontier) != 1 or any(edges.get(n) for n in frontier):
        raise ValueError("MDD requires one terminal at the final layer.")
    terminal = next(iter(frontier))
    if not items:
        return ClauseGroup(model, [])
    transitions = tuple((a, v, b) for a, outgoing in edges.items() for v, b in outgoing.items())
    return _defer_global(
        model,
        lambda: _lower_mdd(model, items, edges, levels, start, terminal),
        facts=_automaton_facts(items, transitions, start, {terminal}),
    )


def _lower_mdd(model, items, edges, levels, start, terminal):
    items = tuple(map(_physical_value, items))
    repeated = len({id(x) for x in items}) != len(items)
    parts, signals = [], {}
    for node, level in sorted(levels.items(), key=lambda p: p[1], reverse=True):
        if node == terminal:
            continue
        item = items[level]
        by_child = {}
        for value, child in edges.get(node, {}).items():
            if item.lb <= value <= item.ub:
                by_child.setdefault(child, []).append(value)
        terms = []
        for child, labels in by_child.items():
            matches = _matches(item, labels, repeated)
            if child == terminal:
                terms.append(_or_indicator(model, matches))
            else:
                with ExactCircuit(model, shared=True) as circuit:
                    terms.append(_and_matching_labels(circuit, signals[child], matches))
        signals[node] = _or_indicator(model, terms)
    parts.append(signals[start])
    return _group(model, parts)

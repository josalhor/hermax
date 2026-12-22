"""Requested thresholds of Boolean counts and order-encoded sums."""

from functools import lru_cache
from itertools import count

from hermax.utils import batcher_odd_even_unary_add_network, _unary_merge_comparator_count
from hermax.internal import _pbamo
from hermax.internal._clause_storage import ClauseStorage
from ..expressions import Clause, ClauseGroup, Literal
from .circuit import ExactCircuit


def _append_implication(clauses, model, antecedent, consequent):
    if antecedent is False or consequent is True:
        return
    literals = []
    if antecedent is not True:
        literals.append(~antecedent)
    if consequent is not False:
        literals.append(consequent)
    if isinstance(clauses, ClauseStorage):
        dims = []
        for lit in literals:
            if not isinstance(lit, Literal):
                raise TypeError("Clause expects Literal operands.")
            if lit._model is not model:
                raise ValueError("Variables belong to different models.")
            dims.append(model._lit_to_dimacs(lit))
        clauses.append(tuple(dims))
    else:
        clauses.append(Clause(model, literals))


def count_clause_upper(count, thresholds):
    if not thresholds:
        return 0
    forward, backward = max(thresholds), count - min(thresholds) + 1
    limit = min(forward, backward)
    clauses = max(0, len(thresholds) - 1) if backward < forward else 0
    if limit == 1:
        return clauses + 3 * (count - 1)
    rows, width = count, 1
    while rows > 1:
        size = min(width, limit)
        clauses += (rows // 2) * 6 * _unary_merge_comparator_count(size, size)
        rows = (rows + 1) // 2
        width *= 2
    return clauses


def reified_count_clause_upper(count, bound):
    """Count the gates reachable from two adjacent ranks of independent inputs.

    The ordinary merge network is reused. Track nonconstant wires, then
    walk backwards from the requested outputs instead of building a DAG.
    Identical subtree shapes and rank requests share their local estimates.
    Interning actual gates can only lower this upper bound.
    """
    assert 2 <= bound <= count // 2
    limit = bound + 1

    @lru_cache(None)
    def merge_cone(left, right, ranks):
        network = batcher_odd_even_unary_add_network(left, right)
        half = network.n // 2
        live = [False] * (half - left) + [True] * left + [False] * (half - right) + [True] * right
        active = []
        for i, j in network:
            a, b = live[i], live[j]
            if a or b:
                active.append((i, j, a, b))
            live[i], live[j] = a and b, a or b
        needed = {network.n - rank for rank in ranks}
        gates = 0
        for i, j, a, b in reversed(active):
            lo, hi = i in needed, j in needed
            if not (lo or hi):
                continue
            needed.discard(i)
            needed.discard(j)
            if a and b:
                gates += int(lo) + int(hi)
                needed.update((i, j))
            elif hi:
                needed.add(i if a else j)
        return (
            gates,
            tuple(sorted(half - i for i in needed if i < half)),
            tuple(sorted(network.n - i for i in needed if i >= half)),
        )

    @lru_cache(None)
    def visit(n, ranks):
        if n == 1 or not ranks:
            return 0
        # The existing adjacent-pair merge tree carries unpaired rows
        # forward. Its left subtree is the largest power of two below n.
        left = 1 << ((n - 1).bit_length() - 1)
        right = n - left
        gates, l, r = merge_cone(min(left, limit), min(right, limit), ranks)
        return gates + visit(left, l) + visit(right, r)

    return 3 * visit(count, (bound, bound + 1))


def count_thresholds(model, literals, thresholds, *, shared=False, packed=False):
    return merge_thresholds(
        model, [[lit] for lit in literals], thresholds, shared=shared, packed=packed
    )


def merge_thresholds(model, chains, thresholds, *, shared=False, _regional=False, packed=False):
    thresholds = tuple(sorted(set(thresholds)))
    if not thresholds:
        return (ClauseStorage() if packed else []), {}
    if not shared:
        return _build_thresholds(model, chains, thresholds, ExactCircuit(model, packed=packed))
    # Preserve occurrence order, chain boundaries and requested ranks:
    # these can affect the particular pruned network and propagation.
    dims = tuple(tuple(model._lit_to_dimacs(lit) for lit in row) for row in chains)
    key = (merge_thresholds, dims, thresholds)

    def build():
        if _regional:
            return _regional_thresholds(model, dims, thresholds)
        with ExactCircuit(model, shared=True) as circuit:
            clauses, outputs = _build_thresholds(model, chains, thresholds, circuit)
        return tuple(clauses), tuple(outputs.items())

    clauses, outputs = model._operation_cache.get_or_create(key, build)
    return (ClauseStorage(clause.dimacs for clause in clauses) if packed else list(clauses)), dict(
        outputs
    )


def _regional_thresholds(model, dims, thresholds):
    """Compile a cold rank network or complete an existing rank pair."""
    cache = model._operation_cache._results
    want_first = 1 in thresholds
    other = cache.get((merge_thresholds, dims, (2,) if want_first else (1, 2)))
    if other is not None:
        second = dict(other[1])[2]
        if not want_first:
            return (), ((2, second),)
        support = cache.get((_regional_thresholds, dims))
        if support is None:
            # A legacy rank-two network has no stored regional root.
            support = [row[0] for row in dims]
        layer = [model._dimacs_to_lit(dim) for dim in support]
        with ExactCircuit(model, shared=True) as circuit:
            width = 3
            while len(layer) > 1:
                layer = [circuit.or_many(layer[i : i + width]) for i in range(0, len(layer), width)]
                width = 4
        first = layer[0]
        _append_implication(circuit.clauses, model, second, first)
        return tuple(circuit.clauses), ((1, first), (2, second))

    inputs = [row[0] for row in dims]
    before = model._top_id()
    rows, top, first, second, support = _pbamo._encode_reified_one_count(inputs, before, want_first)
    model._reserve_literal_ids_up_to(top)
    group = ClauseGroup._from_dimacs_trusted(model, ClauseStorage._wrap(rows))
    model._definitions.publish_packed(model, group, before + 1, top, sorted(map(abs, inputs)))
    second = model._dimacs_to_lit(second)
    if want_first:
        return (), ((1, model._dimacs_to_lit(first)), (2, second))
    cache[(_regional_thresholds, dims)] = tuple(dim for dim in support if dim)
    return (), ((2, second),)


def _prefer_triples(model, inputs, shared):
    # Including the rank links, a ternary merge saves one literal over
    # two binary merges. Each leftover linked pair costs two extra.
    n = len(inputs)
    triples = pairs = 0
    while n > 1:
        groups, remainder = divmod(n, 3)
        triples += groups
        pairs += remainder == 2
        n = groups + bool(remainder)
    if triples < 2 * pairs:
        return False
    ids = [model._lit_to_dimacs(x) for x in inputs]
    if len(set(map(abs, ids))) != len(ids):
        return False
    if shared:
        # Any cached binary subtree needs a previously defined leaf pair.
        for a, b in zip(ids[::2], ids[1::2]):
            lo, hi = sorted((a, b))
            if (
                model._definitions.lookup(("circuit_and", (lo, hi))) is not None
                or model._definitions.lookup(("circuit_and", (-hi, -lo))) is not None
            ):
                return False
    return True


def _triple_thresholds(circuit, inputs, thresholds):
    rows = [(lit, False) for lit in inputs]
    while len(rows) > 1:
        merged = []
        for i in range(0, len(rows), 3):
            group = rows[i : i + 3]
            if len(group) == 1:
                merged.extend(group)
                continue
            first = (
                circuit.or_many(a for a, _ in group) if len(rows) > 3 or 1 in thresholds else None
            )
            if len(group) == 2:
                second = circuit.second(*group[0], *group[1])
            else:
                second = circuit.second_of_three(group)
            if first is not None:
                circuit.link_ranks(first, second)
            merged.append((first, second))
        rows = merged
    return circuit.clauses, {rank: rows[0][rank - 1] for rank in thresholds}


def _build_thresholds(model, chains, thresholds, circuit):
    thresholds = sorted(set(thresholds))
    if not thresholds:
        return [], {}
    limit = max(thresholds)
    total = sum(map(len, chains))
    if thresholds[0] < 1 or limit > total:
        raise ValueError("Count thresholds must be between one and the input count.")
    # For Boolean counts near the upper end, count false inputs instead.
    if total - thresholds[0] + 1 < limit and all(len(row) == 1 for row in chains):
        clauses, outputs = _build_thresholds(
            model,
            [[~literal for literal in reversed(row)] for row in chains],
            [total - threshold + 1 for threshold in reversed(thresholds)],
            circuit,
        )
        inverted = {}
        for threshold in thresholds:
            value = outputs[total - threshold + 1]
            inverted[threshold] = not value if isinstance(value, bool) else ~value
        for lower, upper in zip(thresholds, thresholds[1:]):
            _append_implication(clauses, model, inverted[upper], inverted[lower])
        return clauses, inverted
    if limit == 2 and all(len(row) == 1 for row in chains):
        inputs = [row[0] for row in chains]
        if _prefer_triples(model, inputs, circuit.shared):
            return _triple_thresholds(circuit, inputs, thresholds)
    nodes = {}
    node_ids = count(max(abs(model._lit_to_dimacs(lit)) for row in chains for lit in row) + 1)

    def gate(operation, left, right):
        if isinstance(left, bool):
            return (right if left else False) if operation == "and" else (True if left else right)
        if isinstance(right, bool):
            return gate(operation, right, left)
        if left == right:
            return left
        if left == -right:
            return operation == "or"
        result = next(node_ids)
        nodes[result] = operation, left, right
        return result

    rows = [[model._lit_to_dimacs(lit) for lit in row[:limit]] for row in chains if len(row)]
    while len(rows) > 1:
        merged = []
        for index in range(0, len(rows), 2):
            if index + 1 == len(rows):
                merged.append(rows[index])
                continue
            left, right = rows[index : index + 2]
            if limit == 2:
                a, b = (left + [False])[:2]
                c, d = (right + [False])[:2]
                second = next(node_ids)
                nodes[second] = "second", a, b, c, d
                merged.append([gate("or", a, c), second])
                continue
            network = batcher_odd_even_unary_add_network(len(left), len(right))
            half = network.n // 2
            wires = (
                [False] * (half - len(left))
                + list(reversed(left))
                + [False] * (half - len(right))
                + list(reversed(right))
            )
            for i, j in network:
                a, b = wires[i], wires[j]
                wires[i], wires[j] = gate("and", a, b), gate("or", a, b)
            # Counts above the largest requested threshold cannot affect these outputs.
            merged.append(list(reversed(wires))[: min(limit, len(left) + len(right))])
        rows = merged

    realized = {}

    def realize(value):
        if isinstance(value, bool):
            return value
        if value not in nodes:
            return model._dimacs_to_lit(value)
        if value not in realized:
            operation, *operands = nodes[value]
            inputs = [realize(operand) for operand in operands]
            if operation == "second":
                realized[value] = circuit.second(*inputs)
            else:
                build = circuit.and2 if operation == "and" else circuit.or2
                realized[value] = build(*inputs)
        return realized[value]

    outputs = {threshold: realize(rows[0][threshold - 1]) for threshold in thresholds}
    return circuit.clauses, outputs

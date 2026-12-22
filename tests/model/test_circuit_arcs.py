from itertools import permutations, product

import pytest
from pysat.solvers import Solver

from hermax.model import Model
from hermax.model.globals.all_different import filter_domains
from hermax.model.globals.circuit_arc import circuit_arcs, encoding
from hermax.model.globals.circuit_arc.preprocess import prepare_circuit
from hermax.model.globals.circuit_arc.adaptive import CEPlan, ce_path_estimate
from hermax.model.globals.circuit_arc.subtours import (
    Plan,
    _boundary_index,
    _component_boundary,
    _CircuitArcClauseBuilder,
    _ce,
)


def _is_tour(nodes, selected):
    successors = dict(selected)
    if len(selected) != len(nodes) or len(successors) != len(nodes):
        return False
    root = nodes[0]
    visited = {root}
    at = successors[root]
    while at not in visited:
        visited.add(at)
        at = successors[at]
    return at == root and len(visited) == len(nodes)


@pytest.mark.parametrize("conditional", [False, True])
def test_circuit_arcs_projects_exactly_one_tour(conditional):
    model = Model()
    nodes = ["A", "B", "C", "D"]
    edges = list(product(nodes, repeat=2))
    choices = [model.bool() for _ in edges]
    formula = model.circuit_arcs((u, v, lit) for (u, v), lit in zip(edges, choices))
    guard = model.bool() if conditional else None
    model &= formula.only_if(guard) if conditional else formula
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        # Enumerate non-loop arc assignments, plus one explicit selected loop.
        loop_positions = {i for i, (u, v) in enumerate(edges) if u == v}
        nonloops = [i for i in range(len(edges)) if i not in loop_positions]
        for selected in product((False, True), repeat=len(nonloops)):
            tour = _is_tour(nodes, [edges[i] for i, value in zip(nonloops, selected) if value])
            assumptions = [
                choices[i].id if value else -choices[i].id for i, value in zip(nonloops, selected)
            ]
            assumptions.extend(-choices[i].id for i in loop_positions)
            assert (
                solver.solve(assumptions=assumptions + ([guard.id] if conditional else [])) is tour
            )
            if conditional:
                assert solver.solve(assumptions=[*assumptions, -guard.id])
        assert not solver.solve(assumptions=[choices[0].id] + ([guard.id] if conditional else []))
        if conditional:
            assert solver.solve(assumptions=[choices[0].id, -guard.id])


def test_circuit_arcs_acyclic_without_root_uses_no_rank_variables():
    model = Model()
    n = 12
    edges = [(u, (u + 1) % n) for u in range(n)] + [(u, u + 2) for u in range(n - 2)]
    arcs = [(u, v, model.bool()) for u, v in edges]
    before = model.to_cnf().nv
    model &= model.circuit_arcs(arcs)
    formula = model.to_cnf()
    assert formula.nv == before
    assert len(formula.clauses) == len(arcs)
    result = model.solve()
    assert result.ok
    assert all(result[lit] == ((u + 1) % n == v) for u, v, lit in arcs)


def test_circuit_arcs_component_pruning_is_conditional():
    model = Model()
    guard, shortcut = model.bool(), model.bool()
    arcs = [(u, (u + 1) % 4, model.bool()) for u in range(4)]
    arcs.append((0, 2, shortcut))
    model &= model.circuit_arcs(arcs).only_if(guard)
    assert model.solve(assumptions=[guard, shortcut]).status == "unsat"
    assert model.solve(assumptions=[~guard, shortcut]).ok


def test_circuit_arcs_rejects_branching_components_before_encoding_degrees():
    model = Model()
    guard = model.bool()
    edges = [(0, 1), (1, 2), (2, 1), (2, 0), (0, 3), (3, 4), (4, 3), (4, 0)]
    arcs = [(u, v, model.bool()) for u, v in edges]
    model &= model.circuit_arcs(arcs).only_if(guard)
    assert list(map(list, model.to_cnf().clauses)) == [[-guard.id]]


def test_circuit_arcs_entry_and_exit_distances_shrink_rank_domains():
    model = Model()
    n = 64
    arcs = [(u, (u + step) % n, model.bool()) for u in range(n) for step in (1, 2)]
    model &= model.circuit_arcs(arcs)
    formula = model.to_cnf()
    assert formula.nv - len(arcs) <= 2_000
    assert len(formula.clauses) <= 6_500
    assert model.solve().ok


def test_circuit_arcs_matching_disables_arcs_into_reserved_destinations():
    model = Model()
    # Tails 0 and 1 already need both destinations 2 and 3.
    edges = {
        (u, v): model.bool()
        for u in range(6)
        for v in range(6)
        if v != u and (u >= 2 or v in (2, 3))
    }
    model &= model.circuit_arcs((u, v, lit) for (u, v), lit in edges.items())
    assert (-edges[4, 2].id,) in {tuple(row) for row in model.to_cnf().clauses}
    assert model.solve().ok


def test_circuit_arcs_impossible_matching_is_conditional():
    model = Model()
    guard = model.bool()
    # Every node has an incoming and outgoing candidate, but three tails
    # compete for just two destinations.
    arcs = [
        (u, v, model.bool())
        for u in range(6)
        for v in range(6)
        if v != u and (u >= 3 or v in (3, 4))
    ]
    model &= model.circuit_arcs(arcs).only_if(guard)
    assert list(map(list, model.to_cnf().clauses)) == [[-guard.id]]


def test_circuit_arcs_can_choose_a_root_that_splits_large_components():
    model = Model()
    # Node 0 joins two dense blocks. Start with an arc inside a block
    # so the first node in the input is a poor choice of root.
    edges = [
        (u, v) for block in (range(1, 11), range(11, 21)) for u in block for v in block if u != v
    ]
    edges.extend([(u, 0) for u in range(1, 21)] + [(0, u) for u in range(1, 21)])
    edges.append((10, 11))
    model &= model.circuit_arcs((u, v, model.bool()) for u, v in edges)
    assert model.to_cnf().nv - len(edges) <= 550
    assert model.solve().ok


def test_circuit_arcs_unary_ranks_detect_selected_subtour_by_propagation():
    model = Model()
    model.set_integer_binary_threshold(2)
    edges = {(u, v): model.bool() for u in range(6) for v in range(6) if u != v}
    model &= circuit_arcs(
        model, ((u, v, arc) for (u, v), arc in edges.items()), subtour_strategy="unary"
    )
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        consistent, propagated = solver.propagate(assumptions=[edges[1, 2].id])
        assert consistent and -edges[2, 1].id in propagated
        assert solver.propagate(assumptions=[edges[1, 2].id, edges[2, 1].id])[0] is False
        assert (
            solver.propagate(assumptions=[edges[1, 2].id, edges[2, 3].id, edges[3, 1].id])[0]
            is False
        )


def test_circuit_arcs_public_default_matches_balanced_auto():
    def encode(strategy=None, preprocess="degree_contract"):
        model = Model()
        arcs = [
            (u, v, True if (u, v) == (0, 1) else model.bool())
            for u, v in product(range(6), repeat=2)
            if u != v
        ]
        if strategy is None:
            model &= model.circuit_arcs(arcs)
        else:
            model &= circuit_arcs(
                model, arcs, preprocess_strategy=preprocess, subtour_strategy=strategy
            )
        return tuple(model.to_cnf().clauses)

    automatic = encode("auto")
    assert automatic != encode("unary")
    assert automatic != encode("auto", "none")
    assert encode() == automatic


def test_degree_contract_reuses_an_unchanged_graph():
    model = Model()
    edges = {(u, v): model.bool() for u, v in product(range(4), repeat=2) if u != v}
    size, reduced, units, stats = prepare_circuit(
        model,
        4,
        edges,
        filter_domains=filter_domains,
        strategy="degree_contract",
    )
    assert size == 4 and reduced is edges and not units
    assert stats["vertices_removed"] == 0


def test_degree_contract_keeps_edge_reductions_without_contracting():
    model = Model()
    edges = {(u, v): model.bool() for u, v in product(range(4), repeat=2) if u != v}
    excluded = edges[0, 1]
    edges[0, 0] = excluded
    size, reduced, units, stats = prepare_circuit(
        model,
        4,
        edges,
        filter_domains=filter_domains,
        strategy="degree_contract",
    )
    assert size == 4 and stats["contracted_forced_arcs"] == 0
    assert reduced == {edge: lit for edge, lit in edges.items() if lit is not excluded}
    assert units == [(-excluded.id,)]

    guard = model.bool()
    model &= model.circuit_arcs((u, v, lit) for (u, v), lit in edges.items()).only_if(guard)
    with Solver(name="g4", bootstrap_with=model.to_cnf().clauses) as solver:
        assert solver.solve(assumptions=[guard.id])
        assert not solver.solve(assumptions=[guard.id, excluded.id])
        assert solver.solve(assumptions=[-guard.id, excluded.id])


def test_circuit_arcs_constants_and_shared_signed_literals():
    model = Model()
    choose = model.bool()
    model &= model.circuit_arcs([(0, 1, True), (1, 2, ~choose), (2, 0, ~choose), (1, 0, choose)])
    result = model.solve()
    assert result.ok and not result[choose]


def test_circuit_arcs_retains_a_node_with_only_disabled_arcs():
    model = Model()
    model &= model.circuit_arcs([(0, 1, True), (1, 0, True), (2, 2, False)])
    assert model.solve().status == "unsat"


@pytest.mark.parametrize("conditional", [False, True])
def test_circuit_arcs_registers_only_unguarded_degree_facts(conditional):
    model = Model()
    a, b = [model.bool() for _ in range(2)]
    arcs = [
        (0, 1, a),
        (0, 2, b),
        (1, 2, model.bool()),
        (1, 0, model.bool()),
        (2, 0, model.bool()),
        (2, 1, model.bool()),
    ]
    circuit = model.circuit_arcs(arcs)
    model &= circuit.only_if(model.bool()) if conditional else circuit
    has_fact = any(set(group) == {a.id, b.id} for group in model._known_eo_groups)
    assert has_fact is not conditional


def test_circuit_arcs_works_with_an_incremental_arc_objective():
    model = Model()
    edges = {(u, v): model.bool() for u in range(3) for v in range(3) if u != v}
    expensive = edges[0, 1]
    model.obj.set(5 * expensive + edges[0, 2])
    assert model.solve().cost == 0

    model &= model.circuit_arcs((u, v, arc) for (u, v), arc in edges.items())
    assert model.solve().cost == 1
    forced = model.solve(assumptions=[expensive])
    assert forced.cost == 5 and forced[edges[1, 2]] and forced[edges[2, 0]]
    assert model.solve().cost == 1


def test_circuit_arcs_allows_a_tour_of_two_nodes():
    model = Model()
    chosen = model.bool()
    model &= model.circuit_arcs([(-5, 9, chosen), (9, -5, chosen)])
    result = model.solve()
    assert result.ok and result[chosen]


def test_circuit_arcs_reifies_a_fixed_tour():
    model = Model()
    flag = model.bool()
    constraint = model.circuit_arcs([(0, 1, True), (1, 0, True)])
    model &= constraint.iff(flag)
    assert model.solve().ok
    assert not model.solve(assumptions=[~flag]).ok


def _permutation_witnesses(size, arcs, literal_ids):
    """Project an independent permutation oracle onto the original selectors."""
    expected = set()
    available = {(u, v) for u, v, _ in arcs}
    for path in permutations(range(1, size)):
        tour = set(zip((0, *path), (*path, 0)))
        if not tour <= available:
            continue
        assignment = {}
        for u, v, active in arcs:
            selected = (u, v) in tour
            if isinstance(active, bool):
                if active != selected:
                    break
                continue
            dim = active.id if active.polarity else -active.id
            bit = selected == (dim > 0)
            if assignment.get(abs(dim), bit) != bit:
                break
            assignment[abs(dim)] = bit
        else:
            expected.add(tuple(assignment[dim] for dim in literal_ids))
    return expected


@pytest.mark.parametrize(
    "preprocess",
    [
        "none",
        "degree",
        "bridges",
        "degree_contract",
        "bridges_contract",
        "single_pass",
        "fixpoint_bounded",
        "fixpoint",
    ],
)
@pytest.mark.parametrize(
    "subtours", ["unary", "binary", "binary_order", "vee", "hybrid", "cycles", "auto"]
)
def test_eager_circuit_strategies_match_permutation_oracle(preprocess, subtours, monkeypatch):
    model = Model()
    # Deliberately alias one arc with the negation of another, preserving both variables
    # and constants through preprocessing, planning and abstraction of rank variables.
    selector = model.bool()
    guard = model.bool()
    aliases = {(0, 1): selector, (1, 0): ~selector}
    arcs = [
        (u, v, aliases[u, v] if (u, v) in aliases else model.bool())
        for u, v in product(range(5), repeat=2)
        if u != v
    ]
    arcs.append((4, 4, False))
    literal_ids = sorted({lit.id for _, _, lit in arcs if not isinstance(lit, bool)})
    expected = _permutation_witnesses(5, arcs, literal_ids)
    stats = []

    def unexpected_solve(*args, **kwargs):
        pytest.fail("CircuitArcs must compile before calling a solver")

    with monkeypatch.context() as patch:
        patch.setattr(Model, "solve", unexpected_solve)
        patch.setattr(Solver, "solve", unexpected_solve)
        patch.setattr(Solver, "solve_limited", unexpected_solve)
        group = circuit_arcs(
            model, arcs, preprocess_strategy=preprocess, subtour_strategy=subtours, stats=stats
        )
        model &= group.only_if(guard)
        cnf = model.to_cnf()
    assert cnf.nv == model._top_id()
    assert all(-guard.id in row for row in cnf.clauses)
    assert not model._known_eo_groups
    assert any("strategy" in entry for entry in stats)

    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        # A disabled guard leaves the original selectors unconstrained.
        assert solver.solve(assumptions=[-guard.id, *literal_ids])
        assert solver.solve(assumptions=[-guard.id, *(-dim for dim in literal_ids)])
        actual = set()
        while solver.solve(assumptions=[guard.id]):
            positives = {dim for dim in solver.get_model() if dim > 0}
            values = tuple(dim in positives for dim in literal_ids)
            actual.add(values)
            solver.add_clause([-dim if val else dim for dim, val in zip(literal_ids, values)])
        assert actual == expected


def test_contracted_circuit_keeps_original_literals_and_degree_facts():
    model = Model()
    a, b = [model.bool() for _ in range(2)]
    arcs = [(0, 1, a), (0, 2, b), (1, 2, a), (2, 0, True)]
    stats = []
    model &= circuit_arcs(model, arcs, preprocess_strategy="fixpoint_bounded", stats=stats)
    assert stats[0]["residual_vertices"] == 0
    assert any(set(group) == {a.id, b.id} for group in model._known_eo_groups)
    result = model.solve()
    assert result.ok and result[a] and not result[b]


def test_residual_two_vertex_tour_can_select_both_reciprocal_arcs(monkeypatch):
    model = Model()
    a, b, forced, guard = [model.bool() for _ in range(4)]
    arcs = [(0, 1, a), (1, 2, forced), (2, 0, b)]

    def contracted(*args, **kwargs):
        return 2, {(0, 1): a, (1, 0): b}, [(forced.id,)], {}

    monkeypatch.setattr(encoding, "prepare_circuit", contracted)
    model &= circuit_arcs(
        model, arcs, preprocess_strategy="degree_contract", subtour_strategy="auto"
    ).only_if(guard)
    assert model.solve(assumptions=[guard, a, b, forced]).ok
    assert model.solve(assumptions=[guard, ~forced]).status == "unsat"
    assert model.solve(assumptions=[~guard, ~forced, ~a, ~b]).ok


@pytest.mark.parametrize("strategy", ["unknown", "order"])
def test_unknown_subtour_strategy_is_rejected_even_for_a_forced_tour(strategy):
    model = Model()
    with pytest.raises(ValueError, match="Unknown subtour strategy"):
        circuit_arcs(model, [(0, 1, True), (1, 0, True)], subtour_strategy=strategy)


@pytest.mark.parametrize("reverse", [False, True])
def test_ce_boundary_cost_counts_multiplicity_and_constants(reverse):
    steps = [
        (None, (), ((0, 0, 1),)),
        (0, (0, 1, 2, 3), ((0, 1, True), (1, 2, 1), (2, 0, -1), (2, 3, 5))),
        (2, (1, 2, 3), ((1, 2, 1), (2, 3, 5), (3, 1, True))),
        (None, (1, 3), ((1, 3, 8), (3, 1, 9))),
    ]
    schedule = CEPlan(steps, 5, 9, 20)
    entries = [(0, True), (0, 1), (1, False), (2, -3), (2, -3), (9, 7)]
    exits = [(0, False), (1, 1), (2, True), (3, -1)]
    a, c, l = schedule.auxiliaries, schedule.clauses, schedule.literals
    for anchor, group, edges in steps:
        if anchor is None:
            continue
        for u, v, gate in edges:
            if reverse and u != anchor and v != anchor:
                c += 1
                l += 2 + int(gate is not True)
        for u, gate in (*entries, *exits):
            if u in group and gate is not False:
                count = len(group) - 1 if u == anchor else 1
                c += count
                l += count * (1 + int(gate is not True))
    assert ce_path_estimate(schedule, entries, exits, reverse=reverse) == (a, c, l)


def test_virtual_clause_plan_streams_noncontiguous_auxiliary_ids():
    plan = Plan("test", [(1, -3, 4), (), (-4, 5), (2,)], 3, 5, 6)
    fresh_ids = iter((17, 91))
    stream = plan.iter_materialized(lambda: next(fresh_ids))
    assert iter(stream) is stream
    assert list(stream) == [(1, -3, 17), (), (-17, 91), (2,)]
    assert plan.rows == [(1, -3, 4), (), (-4, 5), (2,)]


def test_sparse_boundary_index_preserves_order_and_multiplicity():
    boundary = [(i % 20, i + 1) for i in range(100)]
    boundary[7] = (1, True)
    boundary[9] = (1, False)
    boundary[11] = (1, 1)
    boundary[13] = (1, 1)
    for vertices in ((5, 1), tuple(range(20)), (100,)):
        relevant = lambda rows: [(u, g) for u, g in rows if u in vertices and g is not False]
        assert relevant(
            _component_boundary(boundary, _boundary_index(boundary), vertices)
        ) == relevant(boundary)


def test_sparse_ce_emits_boundary_rows_in_original_order():
    steps = [(0, (0, 1, 2), ((0, 1, 2), (1, 2, 3), (2, 0, 4)))]
    schedule = CEPlan(steps, 2, 3, 7)
    entries = [(u, 5) for u in range(3, 30)] + [(2, 1), (0, True), (1, False), (2, 1), (1, -5)]
    exits = [(u, 5) for u in range(3, 30)] + [(1, 2), (0, -3), (2, True)]
    builder = _CircuitArcClauseBuilder(10)
    _ce(builder, schedule, entries, exits, path=True)
    assert builder.rows == [
        (-2, 11),
        (-3, -11, 12),
        (-3, 11, -12),
        (-4, -12),
        (-1, -12),
        (11,),
        (12,),
        (-1, -12),
        (5, -11),
        (-2, 11),
        (3, -11),
        (3, -12),
        (12,),
    ]

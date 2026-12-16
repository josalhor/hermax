"""Recognition requires a complete ordered family, not a heuristic match."""

from itertools import combinations
from hermax.model.compilation.presolve.engine import Domain
from hermax.model.compilation.presolve.ordered_forbidden import recognize


def family(n=6):
    return [(pos, ((i, 1), (j, -2), (k, 1)), 0)
            for pos, (i, j, k) in enumerate(combinations(range(n), 3))]


def test_complete_family_is_exact_on_every_ordered_assignment():
    rows = family()
    orders = [(i, i+1) for i in range(5)]
    result, = recognize(orders, rows, [Domain(1, 12)] * 6)
    assert result.owners == tuple(range(6))
    assert result.positions == tuple(range(20))
    forbidden = set(result.forbidden)
    for assignment in combinations(range(1, 13), 6):
        expected = all(assignment[i] + assignment[k] != 2 * assignment[j]
                       for i, j, k in combinations(range(6), 3))
        assert expected == not_any(forbidden, assignment)


def not_any(forbidden, assignment):
    return not any(t in forbidden for t in combinations(assignment, 3))


def test_missing_order_or_disequality_disables_replacement():
    rows = family()
    orders = [(i, i+1) for i in range(5)]
    domains = [Domain(1, 12)] * 6
    for i in range(5):
        assert not recognize(orders[:i] + orders[i+1:], rows, domains)
    # A duplicate cannot disguise a missing triple.
    assert not recognize(orders, rows[:-1] + rows[:1], domains)
    assert not recognize(orders, rows, domains, max_span=11)
    assert not recognize(orders, rows, domains, max_clauses=1)


def test_normalization_accepts_equivalent_scaled_rows():
    rows = family()
    i, terms, rhs = rows[0]
    rows[0] = (i, tuple((v, -3*c) for v, c in terms), -3*rhs)
    assert recognize([(i, i+1) for i in range(5)], rows, [Domain(1, 12)] * 6)

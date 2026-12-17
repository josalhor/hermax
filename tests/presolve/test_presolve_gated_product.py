"""Inverse product cuts must be valid even when cutoffs or guards are absent."""

from itertools import product

import test_arithmetic  # Load the solver-free package.
from _presolve_test_target.engine import Domain, Row
from _presolve_test_target.guarded import product_bounds
from _presolve_test_target.planner import Entry


from functools import partial

inverse_product_bounds = product_bounds
conditional_product_bounds = partial(product_bounds, scoped=True)


def hard(terms, lo=None, hi=None):
    return Entry(Row.make(terms, lo, hi))


def guarded(terms, guard):
    return Entry(Row.make(terms, 0, 0), hard=False, guard=guard)


def instance(complement=False):
    # Two source slots, two bits (one optionally complemented), one extra
    # objective flag and four exact gated copies. The total budget is 2.
    domains = [Domain(0, 1)] * 3 + [Domain(0, 3)] * 6
    integers, booleans = set(range(3, 9)), {0, 1, 2}
    entries = [hard([(3, 1), (4, 1)], 3, 3)]
    for x, y, z in ((3, 5, 6), (4, 7, 8)):
        for target, gate, active in ((y, 0, 1), (z, 1, int(not complement))):
            entries.extend(
                [
                    guarded([(x, 1), (target, -1)], (gate, active)),
                    guarded([(target, 1)], (gate, 1 - active)),
                ]
            )
    flags = [(0, 1), (1, -2 if complement else 2), (2, 1)]
    constant = 2 if complement else 0
    # printed <= 3 * total_production - other_demands.
    for y, z, other in ((5, 6, 4), (7, 8, 3)):
        entries.append(
            hard([(y, 1), (z, 2)] + [(g, -3 * a) for g, a in flags], hi=3 * constant - other)
        )
    cutoff = hard(flags, hi=2 - constant)
    expected = Row.make(flags[:2], hi=1 - constant)
    return entries, cutoff, expected, domains, integers, booleans


def check(entries, domains, inferred):
    feasible = 0
    for values in product(*(range(d.lo, d.hi + 1) for d in domains)):
        if all(e.row.holds(values) for e in entries if e.hard or values[e.guard[0]] == e.guard[1]):
            feasible += 1
            assert all(r.holds(values) for r, _ in inferred)
    return feasible


def test_cutoff_scoping_and_complemented_production():
    for complement in (False, True):
        entries, cutoff, expected, domains, ints, flags = instance(complement)
        args = domains, ints, flags
        assert not inverse_product_bounds(entries, *args)[0]
        inferred, used = inverse_product_bounds(entries + [cutoff], *args)
        assert inferred == ((expected, "gated_product_upper"),)
        assert used <= 30000
        assert check(entries + [cutoff], domains, inferred) > 0
        # The same cutoff must not be used when guarded.
        scoped = Entry(cutoff.row, hard=False, guard=(2, 1))
        assert not inverse_product_bounds(entries + [scoped], *args)[0]
        # Removing any one exact copy premise invalidates the recognition.
        for j in range(1, 9):
            partial = entries[:j] + entries[j + 1 :] + [cutoff]
            assert not inverse_product_bounds(partial, *args)[0]
        for budget in range(100):
            partial, used = inverse_product_bounds(entries + [cutoff], *args, work=budget)
            assert used <= budget
            assert all(r == expected for r, _ in partial)


def test_direct_upper_bounds_without_cutoff():
    entries, _, expected, domains, ints, flags = instance()
    entries = entries[:9] + [hard([(5, 1), (6, 2)], hi=2), hard([(7, 1), (8, 2)], hi=3)]
    inferred, _ = inverse_product_bounds(entries, domains, ints, flags)
    assert inferred == ((expected, "gated_product_upper"),)
    assert check(entries, domains, inferred) > 0


def test_lower_bound_scope_is_an_implication_not_a_hard_cut():
    for complement in (False, True):
        entries, cutoff, expected, domains, ints, flags = instance(complement)
        lower = Entry(Row(cutoff.row.a, lo=cutoff.row.hi))
        entries.append(lower)
        scopes, used = conditional_product_bounds(entries, domains, ints, flags)
        assert scopes == ((cutoff.row, (expected,)),)
        assert used <= 30000
        relaxed = 0
        for values in product(*(range(d.lo, d.hi + 1) for d in domains)):
            if not all(
                e.row.holds(values) for e in entries if e.hard or values[e.guard[0]] == e.guard[1]
            ):
                continue
            if cutoff.row.holds(values):
                assert expected.holds(values)
            elif not expected.holds(values):
                relaxed += 1
        assert relaxed > 0
        for budget in range(100):
            _, used = conditional_product_bounds(entries, domains, ints, flags, work=budget)
            assert used <= budget

"""Exact objective shifts along committed hard equality rows.

This is not dominance or symmetry breaking: every feasible assignment keeps
its original cost, including future assumptions and objective reweighting.
"""

from collections import defaultdict


def shift_cost(coefficients, offset, equalities, *, work=30000):
    """Subtract sign-compatible integral multiples of hard equalities.

    Only rows fully contained in the cost support can be used. Every accepted
    shift decreases absolute coefficients without introducing new terms or
    reversing signs. The constant changes by the same multiple of the RHS.
    """
    costs = {i: c for i, c in coefficients.items() if c}
    candidates = []
    used = shifts = 0

    def multiplier(row, sign):
        return min(
            (abs(costs.get(i, 0)) // abs(a)
             if costs.get(i, 0) * a * sign > 0 else 0)
            for i, a in row.a
        )

    for row in equalities:
        used += len(row.a) + 1
        if used > work:
            break
        if not row.eq or len(row.a) < 2:
            continue
        for sign in (1, -1):
            k = multiplier(row, sign)
            if k:
                candidates.append((k * sum(abs(a) for _, a in row.a), sign, row))
    # Stable ties preserve input ordering; prefer large savings first.
    candidates.sort(key=lambda c: -c[0])
    for _, sign, row in candidates:
        used += len(row.a) + 1
        if used > work:
            break
        k = sign * multiplier(row, sign)
        if not k:
            continue
        for i, a in row.a:
            costs[i] -= k * a
        offset += k * row.lo
        shifts += 1
    return {i: c for i, c in costs.items() if c}, offset, shifts


def reduce_integer_objective(model, expression):
    """Use committed arithmetic on actual integer owners and plain Boolean flags.

    Do not identify virtual analysis atoms with physical variables, and do
    not quantize before/after a shift: fractional precision stays unchanged.
    """
    from ..expressions import PBExpr, Term
    from ..variables import IntVar

    if not isinstance(expression, PBExpr) or len(expression.int_terms) + len(expression.terms) < 2:
        return expression
    if type(expression.constant) is not int or any(
        type(t.coefficient) is not int for t in expression.terms
    ):
        return expression
    semantic = model._semantic
    facts = semantic.session.facts
    if facts.inconsistent:
        return expression
    costs = defaultdict(int)
    untouched = []
    for c, x in expression.int_terms:
        if type(c) is not int:
            return expression
        if type(x) is IntVar and not x._is_view:
            i = semantic.owners.get(("int", id(x)))
            if i is not None and i in semantic.integer_ids:
                costs[i] += c
                continue
        untouched.append((c, x))
    # Positive plain flags participate in the same equality shifts. Keep
    # other polarities, negative costs, physical channels and views untouched.
    untouched_bool = []
    flags = {}
    for term in expression.terms:
        lit = term.literal
        i = semantic.owners.get(("bool", lit.id))
        if (term.coefficient > 0 and lit.polarity and i in semantic.bool_ids
                and lit.id not in model._intvar_threshold_owner_by_litid
                and lit.id not in model._binary_int_bits
                and lit.id not in model._intvar_eq_owner_by_litid
                and lit.id not in model._pending_literal_defs):
            costs[i] += term.coefficient
            flags[i] = lit
        else:
            untouched_bool.append(term)
    if len(costs) < 2:
        return expression

    # Use the incidence index rather than scanning every committed row.
    # Work is capped independently of objective size or model history.
    seen = set()
    forms = set()
    rows = []
    work = 30000
    for i in costs:
        for index in facts.incidence.get(i, ()):
            if not work:
                break
            work -= 1
            if index in seen:
                continue
            seen.add(index)
            r = facts.rows[index].row
            # A lower and upper bound on the same form may have been
            # committed separately (e.g. minimum and maximum open count).
            r = facts.ranges.get(r.a, r)
            if r.eq and 2 <= len(r.a) <= len(costs) and r.a not in forms:
                rows.append(r)
                forms.add(r.a)
        if not work:
            break
    if not rows:
        return expression
    reduced, offset, shifts = shift_cost(costs, expression.constant, rows)
    if not shifts:
        return expression
    # Do not silently change a numeric optimization problem into a SAT-only
    # problem just because the entire objective is constant on hard models.
    if not reduced and not untouched and not any(t.coefficient for t in untouched_bool):
        return expression
    semantic.coverage["objective_equality_shifts"] += shifts
    if any(reduced.get(i, 0) != costs[i] for i in flags):
        semantic.coverage["objective_boolean_equality_shifts"] += 1
    return PBExpr(
        model, untouched_bool + [Term(c, flags[i]) for i, c in reduced.items() if i in flags],
        offset,
        int_terms=untouched + [(c, semantic.objects[i]) for i, c in reduced.items() if i not in flags],
    )



def reduce_boolean_objective(model, expression):
    """Use only the existing hard EO index, without changing objective scheduling.

    Keep fractional and negative-offset policies on their original path.
    Signed literal IDs are cost terms (not positive variable IDs).
    """
    from ..expressions import PBExpr, Term
    from ..compilation.presolve.onehot_cost import shift_onehot_cost

    groups = model._structure_facts.eo
    if (not groups or expression.int_terms or len(expression.terms) < 2
            or type(expression.constant) is not int or expression.constant < 0):
        return expression
    costs = defaultdict(int)
    literals = {}
    for term in expression.terms:
        if type(term.coefficient) is not int or term.coefficient < 0:
            return expression
        if term.coefficient:
            dim = model._lit_to_dimacs(term.literal)
            costs[dim] += term.coefficient
            literals[dim] = term.literal
    reduced, offset, shifts = shift_onehot_cost(costs, expression.constant, groups.containing)
    if not shifts:
        return expression
    model._semantic.coverage["objective_onehot_shifts"] += shifts
    return PBExpr(model, [Term(c, literals[i]) for i, c in reduced.items()], offset)

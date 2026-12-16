"""Weighted integer constraints over thresholds and reusable binary views."""

from hermax.internal.pb_normalize import reduce_count_bound
from typing import TYPE_CHECKING

from hermax.encoder._integer_sum import weighted
from ..expressions import ClauseGroup
from .sum import compile_binary_sum, physical_count_sum
from .views import binary_view_ready

if TYPE_CHECKING:
    from ..core import Model
    from ..variables import IntVar


def compile_weighted_sum(
    model: "Model", items: list[tuple["IntVar", int]], bound: int, comparator: str
) -> ClauseGroup:
    """Compile weighted integer counts, retaining any separate AMO/EO clauses."""
    items, bound = physical_count_sum(items, bound)
    if any(owner._binary_primary for owner, _ in items):
        return compile_binary_sum(model, items, bound, comparator)
    reduced = reduce_count_bound(
        [x.ub - x.lb for x, _ in items],
        [c for _, c in items],
        comparator,
        bound,
    )
    if reduced.positive.truth is not None:
        return ClauseGroup._from_dimacs_trusted(model, [] if reduced.positive.truth else [[]])
    coefficients, bound = list(reduced.coefficients), reduced.bound

    chains = [owner._threshold_ids() for owner, _ in items]
    reason = None
    if model._known_amo_groups or model._known_eo_groups:
        literals = {lit if c > 0 else -lit for row, c in zip(chains, coefficients) for lit in row}
        if model._structure_facts.has_overlap(literals):
            reason = "amo"

    if reason is None:
        if model._inc_state.bound:
            model._reserve_literal_ids_up_to(int(model._inc_state.ip_next_vid))
        try:
            cnf = weighted.encode_thresholds(
                chains, coefficients, bound, comparator, model._top_id(), _packed=True
            )
        except weighted.BudgetExceeded as error:
            reason = f"budget={error}"
        else:
            path = "thresholds"
            if all(binary_view_ready(x) for x, _ in items):
                try:
                    candidate = weighted.encode_binary_views(
                        [x._get_binary_view() for x, _ in items],
                        coefficients,
                        bound,
                        comparator,
                        model._top_id(),
                        _packed=True,
                    )
                except weighted.BudgetExceeded:
                    pass
                else:
                    if candidate.nv <= cnf.nv and 2 * len(candidate.clauses) <= len(cnf.clauses):
                        cnf, path = candidate, "cached_binary_bdd"
            model._debug(
                model.DEBUG_COMPILE,
                f"encode path=weighted_integer_{path} op={comparator} clauses={len(cnf.clauses)}",
            )
            return model._cnfplus_to_clausegroup(cnf)

    model._debug(model.DEBUG_COMPILE, f"encode path=weighted_integer_binary reason={reason}")
    normalized = [(x, c) for (x, _), c in zip(items, coefficients)]
    return compile_binary_sum(model, normalized, bound, comparator)

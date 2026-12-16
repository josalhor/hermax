from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from typing import TYPE_CHECKING

from hermax.encoder._integer_sum import BINARY, LEAF, assess, encode_order, selection
from hermax.encoder._integer_sum.encoding import binary_pb, channel_cost
from hermax.encoder.pb_enc import EncType as PBEncType
from hermax.internal import _encoding_policy as policy
from hermax.internal.pb_normalize import reduce_count_bound
from .views import binary_view_ready
from .sum_choices import choose_sum_encoding, encode_direct, encode_tree
from hermax.utils import _unary_merge_comparator_count
from ..expressions import ClauseGroup

if TYPE_CHECKING:
    from ..core import Model
    from ..variables import IntVar


def _merge_clause_upper(left: int, right: int, *, equality: bool) -> int:
    comparisons = _unary_merge_comparator_count(left, right)
    links = 2 * (left + right + 2) if equality else left + right + 1
    return 6 * comparisons + links


def sum_tree_exceeds_limit(widths) -> bool:
    heap = list(widths)
    heapify(heap)
    clauses = 0
    while len(heap) > 1:
        left, right = heappop(heap), heappop(heap)
        if left:
            clauses += _merge_clause_upper(left, right, equality=True) + left + right - 1
            if policy.exceeds_limits(clauses=clauses):
                return True
        heappush(heap, left + right)
    return False


def direct_addition_clause_count(left: int, right: int, result: int, bound: int) -> int:
    """Count the useful threshold pairs in a diagonal band of the input grid."""
    if bound < 0:
        return 1

    def below(total):
        def triangle(k):
            return max(0, k + 1) * max(0, k + 2) // 2

        return (
            triangle(total)
            - triangle(total - left - 1)
            - triangle(total - right - 1)
            + triangle(total - left - right - 2)
        )

    return below(bound + 1) - below(bound - result)


def addition_encoding(left: int, right: int, result: int, delta: int, *, equality=False) -> str:
    last = min(left + right, max(0, delta + result + 1))
    merge = _merge_clause_upper(min(left, last), min(right, last), equality=equality)
    if equality:
        return "general" if policy.exceeds_limits(clauses=merge) else "merge"
    direct = direct_addition_clause_count(left, right, result, delta + result)
    if policy.exceeds_limits(clauses=min(direct, merge)):
        return "general"
    return "direct" if direct <= merge else "merge"


def physical_count_sum(items, bound):
    """Translate count offsets along with the physical owners.

    Native sum encoders consume x-lb, not x. Substituting a compact owner
    without shifting the bound changes the constraint's meaning.
    """
    from ..variables import IntVar

    mapped = []
    for owner, coefficient in items:
        physical = owner._physical_integer() if type(owner) is IntVar else owner
        bound += coefficient * (owner.lb - physical.lb)
        mapped.append((physical, coefficient))
    return mapped, bound


def compile_binary_sum(
    model: "Model", items: list[tuple["IntVar", int]], bound: int, comparator: str
) -> ClauseGroup:
    items, bound = physical_count_sum(items, bound)
    model._reserve_bound_backend_ids()
    views = [owner._get_binary_view() for owner, _ in items]
    cnf = binary_pb(
        views,
        [c for _, c in items],
        bound,
        comparator,
        model._top_id(),
        encoding=PBEncType.bounded,
    )
    model._debug(
        model.DEBUG_COMPILE,
        f"encode path=integer_sum_binary op={comparator} clauses={len(cnf.clauses)}",
    )
    return model._cnfplus_to_clausegroup(cnf)


@dataclass(frozen=True, slots=True)
class _OrderPlan:
    kind: str
    bound: int
    orientations: list[int]
    modulus: int
    clauses: int
    variables: int


def _binary_sum_cost(widths, cached):
    bits = [w.bit_length() for w in widths]
    carry_bits = sum((1 << b) - 1 for b in bits).bit_length()
    # Conservative adder bounds, including any new order-to-binary channels.
    clauses = 20 * sum(bits) + 8 * carry_bits
    clauses += sum(channel_cost(w) for w, ready in zip(widths, cached) if not ready)
    variables = 2 * sum(bits) + carry_bits
    variables += sum(b for b, ready in zip(bits, cached) if not ready)
    return clauses, variables


def _plan_order_sum(widths, orientations, order_bound, cached):
    orientations = list(orientations)
    costs = assess(widths, order_bound)
    kind = selection.choose(widths, order_bound, costs, cached, orientations=orientations)
    if kind == BINARY:
        clauses, variables = _binary_sum_cost(widths, cached)
    else:
        selected = costs.leaf if kind == LEAF else costs.whole
        clauses, variables = selected.clauses, selected.variables
    return _OrderPlan(kind, order_bound, orientations, costs.modulus, clauses, variables)


def _encode_order_plan(model, items, bound, comparator, plan):
    if plan.kind == BINARY:
        return compile_binary_sum(model, items, bound, comparator)
    model._reserve_bound_backend_ids()
    chains = []
    for (owner, _), sign in zip(items, plan.orientations):
        row = owner._threshold_ids()
        chains.append(row if sign > 0 else [-lit for lit in reversed(row)])
    cnf = encode_order(
        chains,
        plan.bound,
        model._top_id(),
        plan.kind,
        plan.modulus if plan.kind != LEAF else 0,
        _packed=True,
    )
    model._debug(
        model.DEBUG_COMPILE,
        f"encode path=integer_sum_{plan.kind} op={comparator} clauses={len(cnf.clauses)}",
    )
    return model._cnfplus_to_clausegroup(cnf)


def compile_sum(
    model: "Model", items: list[tuple["IntVar", int]], constant: int, comparator: str
) -> ClauseGroup:
    """Compile equal-magnitude signed rank sums, retaining the public order view."""
    if comparator == "<":
        comparator, bound = "<=", -constant - 1
    elif comparator == ">":
        comparator, bound = ">=", -constant + 1
    else:
        bound = -constant
    items, bound = physical_count_sum(items, bound)
    if any(owner._binary_primary for owner, _ in items):
        return compile_binary_sum(model, items, bound, comparator)
    widths = [owner.ub - owner.lb for owner, _ in items]
    coefficients = [coefficient for _, coefficient in items]
    reduced = reduce_count_bound(widths, coefficients, comparator, bound)
    if reduced.positive.truth is not None:
        return ClauseGroup._from_dimacs_trusted(model, [] if reduced.positive.truth else [[]])
    if tuple(coefficients) != reduced.coefficients:
        items = [(owner, c) for (owner, _), c in zip(items, reduced.coefficients)]
    bound = reduced.bound
    cached = [binary_view_ready(owner) for owner, _ in items]
    comparisons = ("<=", ">=") if comparator == "==" else (comparator,)
    plans = [_plan_order_sum(widths, *reduced.oriented(op), cached) for op in comparisons]
    binary_fallback = all(plan.kind == BINARY for plan in plans) or policy.exceeds_limits(
        clauses=sum(plan.clauses for plan in plans)
    )
    if len(items) >= 3 and max(widths, default=0) > 1:
        direct_orientations, direct_bound = reduced.oriented(comparator)
        orientations = list(direct_orientations)
        normalized_op = "<=" if comparator == ">=" else comparator
        baseline_clauses, baseline_variables = (
            _binary_sum_cost(widths, cached)
            if binary_fallback
            else (sum(plan.clauses for plan in plans), sum(plan.variables for plan in plans))
        )
        kind, tree = choose_sum_encoding(
            widths,
            direct_bound,
            normalized_op,
            baseline_clauses,
            baseline_variables,
        )
        if kind != "current":
            model._debug(model.DEBUG_COMPILE, f"encode path=integer_sum_{kind} op={comparator}")
            if kind == "direct":
                return encode_direct(model, items, orientations, direct_bound, normalized_op)
            return encode_tree(model, items, orientations, direct_bound, normalized_op, tree)
    if binary_fallback:
        return compile_binary_sum(model, items, bound, comparator)
    groups = [
        _encode_order_plan(model, items, bound, op, plan) for op, plan in zip(comparisons, plans)
    ]
    return groups[0] if len(groups) == 1 else groups[0] & groups[1]

"""Plan comparisons in the integer domain before Boolean lowering.

Handles supported unary functions of order domains and shifted comparisons
with ready binary ladders. Other shapes retain the existing compiler.
Planning allocates no SAT variables and emits no clauses.
"""

from dataclasses import dataclass
from math import gcd
from operator import le, lt, ge, gt, eq, ne

from ..expressions import AbsExpr, DivExpr, ModExpr, ScaleExpr, _LazyIntExpr, ClauseGroup
from ..variables import IntVar
from ..integer.binary import equal_relation, ladder_ready, order_relation
from .domain_frontier import monotone_leq_cuts, complement_leq_cuts

_COMPARE = {"<=": le, "<": lt, ">=": ge, ">": gt, "==": eq, "!=": ne}
_SCAN_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class UnaryTerm:
    root: IntVar
    operations: tuple
    direction: int  # +1 nondecreasing, -1 nonincreasing, 0 unknown

    def value(self, x):
        for kind, arg in self.operations:
            if kind == "offset":
                x += arg
            elif kind == "div":
                x //= arg
            elif kind == "scale":
                x *= arg
            elif kind == "abs":
                x = abs(x)
            else:
                x %= arg
        return x


def unary_term(item):
    if type(item) is IntVar:
        if item._offset_source is not None:
            term = unary_term(item._offset_source)
            if term is None:
                return None
            return UnaryTerm(term.root, (*term.operations, ("offset", item._offset_delta)), 1)
        if item._compact_owner is not None:
            item = item._compact_owner
        if item._binary_primary:
            return None
        return UnaryTerm(item, (), 1)
    if isinstance(item, IntVar):
        # Nonlinear IntVar subclasses may materialize just by reading a slot.
        return None
    if not isinstance(item, (DivExpr, ScaleExpr, AbsExpr, ModExpr)):
        return None
    if item._realized is not None:
        return None
    term = unary_term(item._src)
    if term is None:
        return None
    direction = term.direction
    if isinstance(item, DivExpr):
        op = ("div", item._divisor)
    elif isinstance(item, ScaleExpr):
        op = ("scale", item._factor)
        if item._factor < 0:
            direction = -direction
    elif isinstance(item, AbsExpr):
        op = ("abs", 0)
        if item._src.ub <= 0:
            direction = -direction
        elif item._src.lb < 0:
            direction = 0
    else:
        op = ("mod", item._divisor)
        direction = 0
    # Nonmonotone derived values may communicate information between
    # consumers through a shared representation that source bounds cannot.
    if direction == 0:
        return None
    return UnaryTerm(term.root, (*term.operations, op), direction)


@dataclass(frozen=True, slots=True)
class DomainGroup:
    root: IntVar
    terms: tuple

    def value(self, x):
        return sum(c * term.value(x) for c, term in self.terms)

    @property
    def direction(self):
        ds = {term.direction * (1 if c > 0 else -1) for c, term in self.terms if c}
        return next(iter(ds)) if len(ds) == 1 else 0


@dataclass(frozen=True, slots=True)
class DomainComparison:
    groups: tuple[DomainGroup, ...]
    constant: int
    comparator: str


class _ComparisonPlan:
    __slots__ = ()

    def reify(self, model, indicator, conditions):
        positive = self.emit(model).only_if(indicator)
        for condition in conditions:
            positive = positive.only_if(condition)
        negative = self.emit(model, negate=True).only_if(~indicator)
        for condition in conditions:
            negative = negative & condition.only_if(~indicator)
        return positive & negative


@dataclass(frozen=True, slots=True)
class CutPlan(_ComparisonPlan):
    # Each cut is (root index, threshold value, positive polarity).
    # All rows are symbolic until emit, including the empty clause.
    roots: tuple[IntVar, ...]
    rows: tuple
    reverse: tuple

    def emit(self, model, *, negate=False):
        rows = self.reverse if negate else self.rows
        return ClauseGroup._from_dimacs_trusted(
            model,
            (
                [
                    model._lit_to_dimacs(self.roots[i] >= rank) * (1 if positive else -1)
                    for i, rank, positive in row
                ]
                for row in rows
            ),
        )


@dataclass(frozen=True, slots=True)
class ShiftedOrderPlan(_ComparisonPlan):
    left: IntVar
    right: IntVar
    target: int
    comparator: str

    def emit(self, model, *, negate=False):
        x, y, c, op = self.left, self.right, self.target, self.comparator
        if negate:
            op = {"==": "!=", "!=": "==", "<=": ">", ">=": "<", "<": ">=", ">": "<="}[op]
        if op in ("<=", "<"):
            return x._ladder_order_implications(y, c - (op == "<"))
        if op in (">=", ">"):
            return y._ladder_order_implications(x, -c - (op == ">"))
        if op == "==":
            return x._ladder_order_implications(y, c) & y._ladder_order_implications(x, -c)
        # Negated equality is a disjunction of the two strict comparisons.
        selector = model.fresh_internal_bool()
        return x._ladder_order_implications(y, c - 1).only_if(
            selector
        ) & y._ladder_order_implications(x, -c - 1).only_if(~selector)


@dataclass(frozen=True, slots=True)
class DirectLadderPlan(_ComparisonPlan):
    left: IntVar
    right: IntVar
    target: int
    comparator: str

    def emit(self, model, *, negate=False):
        x, y = self.left._lowering_integer(), self.right._lowering_integer()
        op = self.comparator
        if negate:
            op = {"==": "!=", "!=": "==", "<=": ">", ">=": "<", "<": ">=", ">": "<="}[op]
        if op != "!=":
            return ShiftedOrderPlan(x, y, self.target, op).emit(model)
        lo = max(x.lb, y.lb + self.target)
        hi = min(x.ub, y.ub + self.target)
        return ClauseGroup._from_dimacs_trusted(model, (
            tuple(-model._lit_to_dimacs(atom)
                  for atom in (*x._exact_value_atoms(value),
                               *y._exact_value_atoms(value - self.target)))
            for value in range(lo, hi + 1)
        ))


@dataclass(frozen=True, slots=True)
class DirectBinaryPlan(_ComparisonPlan):
    left: IntVar
    right: IntVar
    target: int
    comparator: str

    def emit(self, model, *, negate=False):
        x, y, c, op = self.left, self.right, self.target, self.comparator
        if negate:
            op = {"==": "!=", "!=": "==", "<=": ">", ">=": "<", "<": ">=", ">": "<="}[op]
        if op in ("==", "!="):
            return equal_relation(x, y, negate=op == "!=")
        if op in ("<=", "<"):
            return order_relation(x, y, c - (op == "<"))
        return order_relation(y, x, -c - (op == ">"))


def _ready_shifted_order(model, lhs, op, rhs):
    """Recognize x - y OP c before lowering to weighted Boolean terms.

    A complete ladder retains its existing propagation path. Aligned primary
    binary representations instead use the direct bit comparator, with no
    threshold ladder or general weighted-sum circuit.
    """
    if op not in _COMPARE or lhs.terms or rhs.terms:
        return None
    if len(lhs.int_terms) + len(rhs.int_terms) < 2:
        return None
    terms = {}
    for expr, sign in ((lhs, 1), (rhs, -1)):
        for coefficient, item in expr.int_terms:
            if (
                type(item) is not IntVar
                or not model._is_integral_number(coefficient)
            ):
                return None
            _, previous = terms.get(id(item), (item, 0))
            terms[id(item)] = item, previous + sign * int(coefficient)
    parts = [(item, coefficient) for item, coefficient in terms.values() if coefficient]
    if len(parts) != 2:
        return None
    (x, a), (y, b) = parts
    if abs(a) != 1 or a != -b:
        return None
    model._validate_integral_pbexpr(lhs)
    model._validate_integral_pbexpr(rhs)
    if a < 0:
        x, y = y, x
    target = int(rhs.constant) - int(lhs.constant)
    if not x._binary_primary and not y._binary_primary:
        return DirectLadderPlan(x, y, target, op)
    if not (x._binary_primary and y._binary_primary):
        return None
    if ladder_ready(x) and ladder_ready(y):
        return ShiftedOrderPlan(x, y, target, op)
    if op in ("==", "!="):
        aligned = target == 0 and x.lb == y.lb
    elif op in ("<=", "<"):
        aligned = y.lb + target - (op == "<") - x.lb in (0, -1)
    else:
        aligned = x.lb - target - (op == ">") - y.lb in (0, -1)
    if aligned:
        return DirectBinaryPlan(x, y, target, op)
    return None


def analyze(model, lhs, op, rhs):
    if lhs.terms or rhs.terms or op not in _COMPARE:
        return None
    if not any(isinstance(v, _LazyIntExpr) for expr in (lhs, rhs) for _, v in expr.int_terms):
        return None
    groups = {}
    for expr, sign in ((lhs, 1), (rhs, -1)):
        for coefficient, item in expr.int_terms:
            term = unary_term(item)
            if term is None:
                return None
            groups.setdefault(id(term.root), (term.root, []))[1].append((sign * coefficient, term))
    if not 1 <= len(groups) <= 2:
        return None
    model._validate_integral_pbexpr(lhs)
    model._validate_integral_pbexpr(rhs)
    return DomainComparison(
        tuple(DomainGroup(root, tuple(terms)) for root, terms in groups.values()),
        lhs.constant - rhs.constant,
        op,
    )


def _unary_plan(comparison):
    (group,) = comparison.groups
    root = group.root

    def value(x):
        return comparison.constant + group.value(x)

    if group.direction:
        flip = group.direction

        def first(strict):
            lo, hi = root.lb, root.ub + 1
            while lo < hi:
                mid = (lo + hi) // 2
                if flip * value(mid) >= int(strict):
                    hi = mid
                else:
                    lo = mid + 1
            return lo

        ge0, gt0 = first(False), first(True)
        segments = [(root.lb, ge0 - 1, -flip), (ge0, gt0 - 1, 0), (gt0, root.ub, flip)]
    else:
        if root.ub - root.lb + 1 > _SCAN_LIMIT:
            return None
        segments = [(x, x, value(x)) for x in range(root.lb, root.ub + 1)]
    runs = []
    for lo, hi, v in segments:
        if lo > hi:
            continue
        truth = _COMPARE[comparison.comparator](v, 0)
        if runs and runs[-1][2] == truth:
            runs[-1] = (runs[-1][0], hi, truth)
        else:
            runs.append((lo, hi, truth))
        if len(runs) > 3:
            return None
    positive, negative = [], []
    for lo, hi, truth in runs:
        row = []
        if lo > root.lb:
            row.append((0, lo, False))
        if hi < root.ub:
            row.append((0, hi + 1, True))
        (negative if truth else positive).append(tuple(row))
    return CutPlan((root,), tuple(positive), tuple(negative))


def _binary_plan(comparison):
    op = comparison.comparator
    if op not in ("<=", "<", ">=", ">"):
        return None
    groups = tuple(sorted(comparison.groups, key=lambda group: group.root.ub - group.root.lb))
    if not all(g.direction for g in groups):
        return None

    sign = 1 if op in ("<=", "<") else -1
    strict = op in ("<", ">")
    bound = -sign * comparison.constant - int(strict)
    widths = [g.root.ub - g.root.lb for g in groups]
    directions = [g.direction * sign for g in groups]

    def value(i, rank):
        g = groups[i]
        return sign * g.value(g.root.lb + rank if directions[i] > 0 else g.root.ub - rank)

    cuts = []
    for row in monotone_leq_cuts(
        widths[0],
        lambda rank: value(0, rank),
        widths[1],
        lambda rank: value(1, rank),
        bound,
    ):
        if len(cuts) >= _SCAN_LIMIT:
            return None
        cuts.append(row)
    reverse = tuple(complement_leq_cuts(*widths, cuts))
    if len(reverse) > _SCAN_LIMIT:
        return None

    def rows(frontier, sign):
        def cut(i, rank):
            if rank == 0:
                return ()
            root = groups[i].root
            return (
                ((i, root.lb + rank, False),)
                if directions[i] * sign > 0
                else ((i, root.ub - rank + 1, True),)
            )

        return tuple(cut(0, i) + (cut(1, limit + 1) if limit >= 0 else ()) for i, limit in frontier)

    return CutPlan(tuple(g.root for g in groups), rows(cuts, 1), rows(reverse, -1))


@dataclass(frozen=True, slots=True)
class FixedPairPlan(_ComparisonPlan):
    assignments: tuple

    def emit(self, model, *, negate=False):
        atoms = tuple(
            model._lit_to_dimacs(lit)
            for variable, value in self.assignments
            for lit in variable._exact_value_atoms(value)
        )
        rows = [tuple(-lit for lit in atoms)] if negate else [(lit,) for lit in atoms]
        return ClauseGroup._from_dimacs_trusted(model, rows)


def _mixed_fixed_pair(lhs, rhs):
    if lhs.terms or rhs.terms or len(lhs.int_terms) + len(rhs.int_terms) != 2:
        return None
    signed = tuple(lhs.int_terms) + tuple((-weight, var) for weight, var in rhs.int_terms)
    (a, x), (b, y) = signed
    if not (
        type(x) is IntVar
        and type(y) is IntVar
        and type(a) is int
        and type(b) is int
        and a
        and b
        and x._binary_primary != y._binary_primary
    ):
        return None
    if not isinstance(lhs.constant, int) or not isinstance(rhs.constant, int):
        return None
    target = rhs.constant - lhs.constant
    if a < 0:
        a, b, target = -a, -b, -target
    yl, yh = sorted((b * y.lb, b * y.ub))
    lo = max(x.lb, -((yh - target) // a))
    hi = min(x.ub, (target - yl) // a)

    divisor = gcd(a, b)
    if lo > hi or target % divisor:
        return CutPlan((), ((),), ())
    step = abs(b) // divisor
    if step > 1:
        residue = (target // divisor) * pow(a // divisor, -1, step) % step
        lo += (residue - lo) % step
    if lo > hi:
        return CutPlan((), ((),), ())
    if lo + step <= hi:
        return None
    return FixedPairPlan(((x, lo), (y, (target - a * lo) // b)))


def hard_ladder_order(constraint):
    """Recognize a permanent-order candidate as left + offset <= right."""
    lhs, op, rhs = constraint._lhs, constraint._op, constraint._rhs
    if op not in ("<=", "<", ">=", ">") or lhs.terms or rhs.terms:
        return None
    if len(lhs.int_terms) + len(rhs.int_terms) != 2:
        return None
    if type(lhs.constant) is not int or type(rhs.constant) is not int:
        return None
    terms = tuple(lhs.int_terms) + tuple((-c, item) for c, item in rhs.int_terms)
    (a, left), (b, right) = terms
    if (
        type(a) is not int
        or type(b) is not int
        or a not in (-1, 1)
        or b != -a
        or left is right
        or type(left) is not IntVar
        or type(right) is not IntVar
        or left._is_view
        or right._is_view
        or left._binary_primary
        or right._binary_primary
    ):
        return None
    offset = lhs.constant - rhs.constant
    if op in (">=", ">"):
        a, offset = -a, -offset
    if a < 0:
        left, right = right, left
    return left, right, offset + (op in ("<", ">"))


def plan_comparison(model, lhs, op, rhs):
    shifted = _ready_shifted_order(model, lhs, op, rhs)
    if shifted is not None:
        return shifted
    if op == "==":
        fixed = _mixed_fixed_pair(lhs, rhs)
        if fixed is not None:
            return fixed
    comparison = analyze(model, lhs, op, rhs)
    if comparison is None:
        return None
    if len(comparison.groups) == 1:
        return _unary_plan(comparison)
    return _binary_plan(comparison)

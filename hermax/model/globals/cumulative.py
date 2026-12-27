"""Cumulative resource constraints with explicit posting and reification."""

from bisect import bisect_right
from heapq import heappop, heappush, nlargest, nsmallest
from itertools import accumulate, combinations, groupby

from hermax.internal.operation_cache import _Identity

from ..expressions import (
    Clause,
    _deferred_constant_constraint,
    Literal,
    PBConstraint,
    PBExpr,
    sum_expr,
    _BooleanComposition,
    _detection_error,
    _ensure_same_model_pair_fast,
)
from ..variables import IntVar
from ..compilation.circuit import ExactCircuit
from .ordering import _order_indicator as _order_indicator
from .common import _defined, _flatten, _group, _integer_items, _physical_value, _defer_global
from ..compilation.presolve.native_metadata import GlobalFacts


# Horizon, in ticks per job, up to which "auto" checks ticks for binary starts.
_TICKS_PER_JOB = 8


def _activity_indicator(model, start, duration, time):
    begins = _order_indicator(model, start, time)
    if begins is False:
        return False
    ends = _order_indicator(model, time, start, 1 - duration)
    with ExactCircuit(model, shared=True) as circuit:
        return circuit.and2(begins, ends)


def _active_job_windows(jobs, ticks=None):
    """Sweep possible activity intervals [lb, ub + duration).

    The active mapping is borrowed until the next iteration. All jobs
    beginning at the same tick enter together, including repeated starts.
    Optional sorted ticks must include every earliest start.
    """
    order = sorted(range(len(jobs)), key=lambda i: jobs[i][0].lb)
    active = {}
    expiry = []
    if ticks is None:
        ticks = (tick for tick, _ in groupby(jobs[i][0].lb for i in order))
    pos = 0
    for tick in ticks:
        while expiry and expiry[0][0] <= tick:
            _, i = heappop(expiry)
            del active[i]
        first = pos
        while pos < len(order) and jobs[order[pos]][0].lb == tick:
            pos += 1
        entering = order[first:pos]
        for i in entering:
            start, duration, _ = jobs[i]
            active[i] = jobs[i]
            heappush(expiry, (start.ub + duration, i))
        yield tick, active, entering


def _overlapping_job_pairs(jobs):
    """Yield each overlapping pair once, with the smaller index first."""
    if jobs and max(s.lb for s, _, _ in jobs) < min(s.ub + d for s, d, _ in jobs):
        # All windows share a common tick. Direct enumeration avoids a
        # sweep when every pair must be considered anyway.
        yield from combinations(range(len(jobs)), 2)
        return
    for _, active, entering in _active_job_windows(jobs):
        for i in entering:
            for j in active:
                if j == i:
                    break
                yield (j, i) if j < i else (i, j)


def _residual_plan(jobs, capacity):
    """Conflicting pairs and necessary start checks for positive jobs that fit."""
    if sum(nlargest(2, (w for _, _, w in jobs))) <= capacity:
        return None
    pairs = []
    for i, j in _overlapping_job_pairs(jobs):
        if jobs[i][2] + jobs[j][2] > capacity:
            pairs.append((i, j))
    pairs.sort()
    if not pairs:
        return None
    if sum(nsmallest(2, (w for _, _, w in jobs))) > capacity:
        return pairs, []

    # At most one heavy job can run. For each heavy weight include all
    # compatible light jobs. Between earliest starts the possible active
    # set only shrinks, so the sweep is independent of the horizon.
    needed = set()
    for t, active, _ in _active_job_windows(jobs):
        weights = sorted(jobs[i][2] for i in active)
        split = bisect_right(weights, capacity // 2)
        light, heavy = weights[:split], weights[split:]
        total = list(accumulate(light, initial=0))
        best = [0]
        for w in heavy:
            best.append(max(best[-1], w + total[bisect_right(light, capacity - w)]))
        for i in active:
            s, _, w = jobs[i]
            if i in needed or s.ub < t:
                continue
            if 2 * w > capacity:
                maximum = w + total[bisect_right(light, capacity - w)]
            else:
                maximum = max(total[-1], best[bisect_right(heavy, capacity - w)])
            if maximum > capacity:
                needed.add(i)

    # At the latest start in an overload every other running job must
    # overlap this anchor and be compatible with it. Keep only those terms.
    candidates = {i: [] for i in needed}
    if candidates:
        for i, j in _overlapping_job_pairs(jobs):
            s, _, w = jobs[i]
            other, _, r = jobs[j]
            if w + r <= capacity:
                if i in candidates and other.lb <= s.ub:
                    candidates[i].append(j)
                if j in candidates and s.lb <= other.ub:
                    candidates[j].append(i)
    return pairs, [(i, sorted(candidates[i])) for i in sorted(candidates)]


def _task_load(model, time, jobs):
    terms = []
    for start, duration, demand in jobs:
        active = True if start is time else _activity_indicator(model, start, duration, time)
        if active is not False:
            terms.append(demand if active is True else demand * active)
    return sum_expr(terms)


class _CumulativeEncoding:
    def __init__(self, model, jobs, capacity, backend):
        self.model = model
        self.jobs = jobs
        self.capacity = capacity
        self.begin = min((s.lb for s, _, _ in jobs), default=0)
        self.end = max((s.ub + 1 for s, _, _ in jobs), default=0)
        work = sum(s.ub - s.lb + 1 for s, _, _ in jobs)
        self.backend = (
            ("task" if work < self.end - self.begin else "time") if backend == "auto" else backend
        )
        self._redundant = None
        self._positive = None
        self._negative = None
        self._variable_events = backend != "time" and any(
            start._binary_primary for start, _, _ in jobs
        )
        self._point_loads = {}

        # Only fixed mandatory jobs on the variable-valued start path.
        self._residual = None
        if (
            self._variable_events
            and all(w <= capacity for _, _, w in jobs)
            and not self._cannot_overload()
        ):
            self._residual = _residual_plan(jobs, capacity)

        # On short horizons checking every tick is smaller than comparing
        # binary starts for each pair of jobs. Purely disjunctive plans need
        # only the pairwise orders, so they keep them on any horizon.
        disjunctive = self._residual is not None and not self._residual[1]
        if (
            backend == "auto"
            and self._variable_events
            and not disjunctive
            and self.end - self.begin <= _TICKS_PER_JOB * len(jobs)
        ):
            self._variable_events = False
            self._residual = None

    def _residual_parts(self):
        model, jobs, capacity = self.model, self.jobs, self.capacity
        pairs, checks = self._residual

        def before(left, width, right):
            # A tight ordering fixes both endpoints. Expose that directly
            # even when the binary comparator would hide the bound.
            if left is not right and left.lb + width == right.ub:
                with ExactCircuit(model, shared=True) as circuit:
                    return circuit.and2(left == left.lb, right == right.ub)
            return _order_indicator(model, left, right, width)

        parts = []
        for i, j in pairs:
            s, d, _ = jobs[i]
            other, width, _ = jobs[j]
            directions = (before(s, d, other), before(other, width, s))
            parts.append(Clause(model, [lit for lit in directions if lit is not False]))
        for i, candidates in checks:
            start, _, demand = jobs[i]
            load = _task_load(model, start, (jobs[j] for j in candidates))
            parts.append(load <= capacity - demand)
        return parts

    def _cannot_overload(self):
        if self._redundant is None:
            if sum(demand for _, _, demand in self.jobs) <= self.capacity:
                self._redundant = True
            else:
                events = {}
                for start, duration, demand in self.jobs:
                    end = start.ub + duration
                    events[start.lb] = events.get(start.lb, 0) + demand
                    events[end] = events.get(end, 0) - demand
                load = 0
                self._redundant = True
                for time in sorted(events):
                    load += events[time]
                    if load > self.capacity:
                        self._redundant = False
                        break
        return self._redundant

    def _loads(self):
        if self._variable_events:
            for start in self._events():
                yield self._load(start)
            return
        # Both tick backends visit all earliest starts in increasing order.
        # Only jobs whose activity windows cover the tick can contribute.
        for tick, active, _ in _active_job_windows(self.jobs, self._events()):
            yield self._load(tick, active.values())

    def _load(self, time, jobs=None):
        if isinstance(time, IntVar):
            key = id(time)
            if key not in self._point_loads:
                self._point_loads[key] = _task_load(self.model, time, self.jobs)
            return self._point_loads[key]
        terms = []
        m = self.model
        true = m._get_bool_constant_literal(True)
        false = m._get_bool_constant_literal(False)
        for start, duration, demand in self.jobs if jobs is None else jobs:
            active = start.in_range(time - duration + 1, time)
            dim = m._lit_to_dimacs(active)
            if dim == m._lit_to_dimacs(false):
                continue
            terms.append(demand if dim == m._lit_to_dimacs(true) else demand * active)
        return sum_expr(terms)

    def _events(self):
        if self._variable_events:
            # Any overload begins at an actual task start. Compare against
            # those variable-valued events instead of enumerating wide times.
            seen = set()
            for start, _, _ in self.jobs:
                if id(start) not in seen:
                    seen.add(id(start))
                    yield start
            return
        if self.backend == "time":
            yield from range(self.begin, self.end)
            return
        intervals = sorted((start.lb, start.ub) for start, _, _ in self.jobs)
        if not intervals:
            return
        lower, upper = intervals[0]
        for lo, hi in intervals[1:]:
            if lo <= upper + 1:
                upper = max(upper, hi)
            else:
                yield from range(lower, upper + 1)
                lower, upper = lo, hi
        yield from range(lower, upper + 1)

    def positive_parts(self, *, pairwise_only=False):
        if self._positive is not None:
            return self._positive
        m, parts = self.model, []
        if self._cannot_overload():
            self._positive = parts
            return parts
        demands = [r for _, _, r in self.jobs]
        exclusive = pairwise_only and sum(nsmallest(2, demands)) > self.capacity
        if self._residual is not None and not exclusive:
            self._positive = self._residual_parts()
            return self._positive
        m._get_bool_constant_literal(True)
        m._get_bool_constant_literal(False)
        if self.capacity == 0:
            self._positive = [False]
            return self._positive
        largest = nlargest(2, demands)
        if len(largest) == 2 and sum(largest) > self.capacity:
            for i, j in _overlapping_job_pairs(self.jobs):
                si, di, ri = self.jobs[i]
                sj, dj, rj = self.jobs[j]
                if ri + rj <= self.capacity:
                    continue
                left = si._relop_intvar(sj, "<=", di)
                right = sj._relop_intvar(si, "<=", dj)
                if left.is_empty() or right.is_empty():
                    continue
                if left.single_clause_or_none() == ():
                    parts.append(right)
                elif right.single_clause_or_none() == ():
                    parts.append(left)
                else:
                    selector = m.bool()
                    parts.extend((left.only_if(selector), right.only_if(~selector)))
        if exclusive and largest[0] <= self.capacity:
            # Pairwise exclusion is sufficient when every pair overloads.
            # The selector is only a witness. Reification needs exact signals,
            # so never cache this posting-only form.
            return parts
        # A load increase can occur only at an actual job start, which is
        # included in the union of possible start times.
        for load in self._loads():
            parts.append(load <= self.capacity)
        self._positive = parts
        return parts

    def negative_parts(self):
        if self._negative is not None:
            return self._negative
        if self._residual is not None:
            violations = [~_defined(self.model, part) for part in self.positive_parts()]
            self._negative = [Clause(self.model, violations)]
            return self._negative
        if self._cannot_overload():
            self._negative = [False]
            return self._negative
        m, parts, witnesses = self.model, [], []
        # Overload is witnessed at a time tick, or at an actual job start.
        for load in self._loads():
            cut = load > self.capacity
            if cut is False:
                continue
            witness = m.bool()
            witnesses.append(witness)
            if cut is not True:
                parts.append(cut.only_if(witness))
        parts.append(Clause(m, witnesses))
        self._negative = parts
        return parts


def _value(assignment, integer):
    return assignment[integer] if isinstance(integer, IntVar) else integer


class _VariableCumulativeEncoding(_CumulativeEncoding):
    """General resource encoding; fixed jobs retain the specialized fast path.

    Activity and conditional demand values are exact definitions and are shared
    by positive and negative forms without constraining the input variables.
    """

    def __init__(self, model, jobs, capacity, backend, presence=None, ends=None):
        self.ends = (None,) * len(jobs) if ends is None else ends
        self.model, self.jobs, self.capacity = model, jobs, capacity
        self.presence = (True,) * len(jobs) if presence is None else presence
        self.begin = min((s.lb for s, _, _ in jobs), default=0)
        self.end = max((s.ub for s, _, _ in jobs), default=self.begin) + 1
        self.backend = backend
        # Actual start events avoid enumerating wide domains. The auto policy
        # is deliberately separate from the fixed-duration encoding's policy.
        self._variable_events = backend == "task"
        if backend == "auto":
            # Variable demand needs a conditional product at every event, so
            # favor fewer events. With fixed demand, unary event comparisons
            # cost more clauses: prefer ticks on moderately sized horizons.
            event_factor = 1 if any(isinstance(r, IntVar) for _, _, r in jobs) else 4
            self._variable_events = event_factor * len(jobs) < self.end - self.begin
            self.backend = "task" if self._variable_events else "time"
        self._positive = self._negative = None
        self._point_loads = {}
        self._products = {}
        self._demand_products = {}

    def _indicator(self, constraint, evaluate=None):
        m = self.model
        if isinstance(constraint, bool):
            return m._get_bool_constant_literal(constraint)
        if isinstance(constraint, Literal):
            return constraint
        result = m._predicate_bool(evaluate) if evaluate is not None else m.bool()
        m._register_literal_definition(result, constraint.iff(result))
        return result

    def _constant_value(self, literal):
        dimacs = self.model._lit_to_dimacs(literal)
        for value, constant in self.model._const_lits.items():
            constant_dimacs = self.model._lit_to_dimacs(constant)
            if dimacs == constant_dimacs:
                return value
            if dimacs == -constant_dimacs:
                return not value
        return None

    def _and(self, left, right):
        m = self.model
        a, b = m._lit_to_dimacs(left), m._lit_to_dimacs(right)
        left_value, right_value = self._constant_value(left), self._constant_value(right)
        if left_value is False:
            return left
        if right_value is False:
            return right
        if left_value is True:
            return right
        if right_value is True or a == b:
            return left
        if a == -b:
            return m._get_bool_constant_literal(False)
        key = tuple(sorted((a, b)))
        if key not in self._products:
            self._products[key] = self._indicator(
                left & right, lambda result: result[left] and result[right]
            )
        return self._products[key]

    def _load(self, time):
        key = ("var", id(time)) if isinstance(time, IntVar) else ("time", time)
        if key in self._point_loads:
            return self._point_loads[key]
        m, terms = self.model, []
        for (start, duration, demand), present, end in zip(self.jobs, self.presence, self.ends):
            if start is time and (duration if isinstance(duration, int) else duration.lb) > 0:
                if present is True:
                    terms.append(demand)
                    continue
                active = present
            # Fixed durations use native order comparisons/range predicates.
            elif start is time:
                active = self._indicator(
                    duration > 0, lambda result, d=duration: _value(result, d) > 0
                )
            elif end is not None and isinstance(duration, IntVar):
                begins = self._indicator(start <= time)
                ends = self._indicator(end > time)
                active = self._and(begins, ends)
            elif isinstance(time, int) and isinstance(duration, int):
                active = start.in_range(time - duration + 1, time)
            else:
                begins = self._indicator(
                    start <= time, lambda result, s=start: result[s] <= _value(result, time)
                )
                end_condition = self._end_condition(start, duration, time)
                ends = self._indicator(
                    end_condition,
                    lambda result, s=start, d=duration: result[s] + _value(result, d)
                    > _value(result, time),
                )
                active = self._and(begins, ends)
            if present is not True:
                active = self._and(present, active)
            if isinstance(demand, int):
                terms.append(demand * active)
            else:
                terms.append(self._demand_contribution(demand, active))
        load = sum_expr(terms)
        self._point_loads[key] = load
        return load

    def _end_condition(self, start, duration, time):
        if isinstance(time, IntVar) and isinstance(duration, int):
            return time._relop_intvar(start, "<", -duration)
        return start + duration > time

    def _demand_contribution(self, demand, active):
        m = self.model
        constant = self._constant_value(active)
        if constant is not None:
            return demand if constant else 0
        key = (id(demand), m._lit_to_dimacs(active))
        if key not in self._demand_products:
            product = m.int(m._reserve_name(None), min(0, demand.lb), max(0, demand.ub))
            # These definitions are total, including for negative input values.
            # Nonnegativity belongs to the cumulative condition, not here.
            m &= (product == demand).only_if(active)
            m &= (product == 0).only_if(~active)
            self._demand_products[key] = product
        return self._demand_products[key]

    def positive_parts(self, *, pairwise_only=False):
        if self._positive is None:
            self._positive = []
            for (_, duration, demand), present in zip(self.jobs, self.presence):
                for value in (duration, demand):
                    if isinstance(value, IntVar) and value.lb < 0:
                        valid = value >= 0
                        self._positive.append(valid if present is True else valid.only_if(present))
                    elif isinstance(value, int) and value < 0:
                        self._positive.append(False if present is True else ~present)
            if isinstance(self.capacity, IntVar) and self.capacity.lb < 0:
                self._positive.append(self.capacity >= 0)
            self._positive.extend(self._load(t) <= self.capacity for t in self._events())
        return self._positive

    def negative_parts(self):
        if self._negative is None:
            # Complement every conjunct, including input validity checks.
            indicators = [self._indicator(part) for part in self.positive_parts()]
            self._negative = [Clause(self.model, [~lit for lit in indicators])]
        return self._negative


class _CumulativeConstraint(_BooleanComposition):
    __slots__ = ("_encoding", "_conditions")

    def __init__(self, encoding, conditions=()):
        self._encoding = encoding
        self._conditions = conditions
        exact = isinstance(encoding, _VariableCumulativeEncoding) or encoding._residual is not None
        super().__init__(
            encoding.model,
            self._positive_group,
            self._negative_group,
            iff_builder=self._equivalence if exact else None,
        )

    def _equivalence(self, flag):
        (violation,) = self._encoding.negative_parts()
        if self._conditions:
            return _group(self._model, [*self._conditions, violation]).iff(~flag)
        return violation.iff(~flag)

    def _parts(self, *, pairwise_only=False):
        m = self._model
        for part in self._encoding.positive_parts(pairwise_only=pairwise_only):
            for condition in self._conditions:
                part = (
                    part.only_if(condition)
                    if isinstance(part, PBConstraint)
                    else m._as_clausegroup(part).only_if(condition)
                )
            yield part

    def _posting_parts(self):
        return self._parts(pairwise_only=not self._conditions) if self._compiled is None else None

    def _positive_group(self):
        return _flatten(self._model, self._parts())

    def _negative_group(self):
        parts = [*self._encoding.negative_parts(), *self._conditions]
        return _flatten(self._model, parts)

    def only_if(self, condition):
        if not isinstance(condition, Literal):
            raise _detection_error()
        _ensure_same_model_pair_fast(self, condition)
        if self._negative is None:
            return super().only_if(condition)
        return _CumulativeConstraint(self._encoding, (*self._conditions, condition))


def cumulative_constraint(
    model,
    starts,
    durations,
    demands,
    capacity,
    *,
    backend="auto",
    presence=None,
    no_overlap=False,
    ends=None,
):
    if isinstance(capacity, bool) or not isinstance(capacity, (int, IntVar)):
        raise TypeError("cumulative() expects an integer or IntVar capacity.")
    if isinstance(capacity, int) and capacity < 0:
        raise ValueError("cumulative() expects nonnegative capacity.")
    if backend not in ("auto", "time", "task") and not (no_overlap and backend == "pairwise"):
        raise ValueError(f"cumulative() backend must be 'auto', 'time', or 'task'; got {backend!r}")
    starts, durations, demands = tuple(starts), tuple(durations), tuple(demands)
    if not (len(starts) == len(durations) == len(demands)):
        raise ValueError("cumulative() expects starts, durations, and demands of equal length.")
    starts = _integer_items(model, starts)
    if ends is not None:
        ends = _integer_items(model, ends)
        if len(ends) != len(starts):
            raise ValueError("Expected one end per task.")
    if presence is not None:
        presence = tuple(presence)
        if len(presence) != len(starts):
            raise ValueError("cumulative() expects one presence flag per task.")
        if any(not isinstance(p, (bool, Literal)) for p in presence):
            raise TypeError("Task presence must be a Boolean literal or constant.")
        if any(isinstance(p, Literal) and p._model is not model for p in presence):
            raise ValueError("Variables belong to different models.")

    for values, label in ((durations, "durations"), (demands, "demands")):
        if any(isinstance(v, bool) or not isinstance(v, (int, IntVar)) for v in values):
            raise TypeError(f"cumulative() expects integer or IntVar {label}.")
        if presence is None and any(isinstance(v, int) and v < 0 for v in values):
            raise ValueError(f"cumulative() does not support negative {label}.")
    parameters = (*durations, *demands, capacity)
    if any(isinstance(v, IntVar) and v._model is not model for v in parameters):
        raise ValueError("Variables belong to different models.")
    if presence is not None and all(p is True for p in presence):
        if any(isinstance(v, int) and v < 0 for v in (*durations, *demands)):
            return _deferred_constant_constraint(model, False)
        presence = None
    flags = (
        (True,) * len(starts)
        if presence is None
        else tuple(
            Literal(model, p.id, p.name, p.polarity) if isinstance(p, Literal) else p
            for p in presence
        )
    )
    finishes = (None,) * len(starts) if ends is None else ends
    active = [
        (s, d, r, flag, end)
        for s, d, r, flag, end in zip(starts, durations, demands, flags, finishes)
        if flag is not False
    ]
    # Do not choose time/event encoding or construct end definitions before
    # the arithmetic planner has selected the physical intervals.
    active = tuple(active)

    rows = []
    if isinstance(capacity, IntVar) and capacity.lb < 0:
        rows.append(PBExpr.from_item(capacity) >= 0)
    for start, duration, demand, flag, end in active:
        if flag is not True:
            continue
        for value in (duration, demand):
            if isinstance(value, IntVar) and value.lb < 0:
                rows.append(PBExpr.from_item(value) >= 0)
        if end is not None:
            rows.append(PBExpr.from_item(start) + duration == end)
        # A compulsory job of positive duration must fit by itself.
        if (duration if isinstance(duration, int) else duration.lb) > 0:
            if isinstance(demand, IntVar) or isinstance(capacity, IntVar):
                rows.append(
                    (
                        PBExpr.from_item(demand)
                        if isinstance(demand, IntVar)
                        else PBExpr(model, [], demand)
                    )
                    <= capacity
                )
    if len(active) <= 64:
        # Minimum-duration prefixes lie entirely in their enclosing window.
        positive = [
            (s, d, dl, rl, flag)
            for s, d, r, flag, _ in active
            if (dl := d if isinstance(d, int) else d.lb) > 0
            and (rl := r if isinstance(r, int) else r.lb) > 0
        ]
        if positive:
            width = max(s.ub + dl for s, _, dl, _, _ in positive) - min(s.lb for s, *_ in positive)
            cap_lo = capacity if isinstance(capacity, int) else max(0, capacity.lb)
            if sum(dl * rl for _, _, dl, rl, _ in positive) > width * cap_lo:
                total = sum_expr(
                    (dl * rl * flag for _, _, dl, rl, flag in positive), PBExpr(model, [], 0)
                )
                rows.append(total <= width * capacity)
        # Mandatory pairs that overload must be ordered.
        bound = capacity if isinstance(capacity, int) else capacity.ub
        mandatory = [(s, d, dl, rl) for s, d, dl, rl, flag in positive if flag is True]
        for (s, d, dl, rl), (t, e, el, ql) in combinations(mandatory, 2):
            if rl + ql <= bound:
                continue
            if s.lb + dl > t.ub:
                rows.append(PBExpr.from_item(t) + e <= s)
            elif t.lb + el > s.ub:
                rows.append(PBExpr.from_item(s) + d <= t)
    return _defer_global(
        model,
        lambda: _lower_cumulative(
            model, active, capacity, backend, presence, no_overlap, ends is not None
        ),
        facts=GlobalFacts(rows=tuple(rows)),
    )


def _lower_cumulative(model, active, capacity, backend, presence, no_overlap, supplied_ends):
    active = tuple(
        (_physical_value(s), _physical_value(d), _physical_value(r), flag, _physical_value(end))
        for s, d, r, flag, end in active
    )
    capacity = _physical_value(capacity)
    parameters = (*[d for _, d, _, _, _ in active], *[r for _, _, r, _, _ in active], capacity)
    jobs = tuple((s, d, r) for s, d, r, _, _ in active)
    present = tuple(flag for _, _, _, flag, _ in active)
    finishes = tuple(end for _, _, _, _, end in active)
    # If each job fits and every pair overloads, capacity reduces to
    # pairwise exclusion, including the zero-duration alternatives.
    pairwise = backend == "pairwise"
    if backend == "auto" and presence is not None:
        fixed = all(isinstance(d, int) for _, d, _ in jobs)
        pair_limit = 3 if fixed or supplied_ends else 2
        pairwise = (no_overlap and fixed and len(jobs) <= 8) or (
            2 <= len(jobs) <= pair_limit
            and isinstance(capacity, int)
            and all(isinstance(r, int) and 0 < r <= capacity for _, _, r in jobs)
            and sum(nsmallest(2, (r for _, _, r in jobs))) > capacity
        )
    if pairwise:
        result = _pairwise_no_overlap(model, active)
    elif presence is not None or any(isinstance(v, IntVar) for v in parameters):
        if not supplied_ends and backend == "auto":
            # Binary arithmetic at each time point is expensive. Share a
            # total end definition across comparisons on nontrivial loads.
            finishes = tuple(
                model.sum_var([s, d])
                if isinstance(d, IntVar) and s._binary_primary and len(jobs) >= 4
                else None
                for s, d, _ in jobs
            )
        result = _CumulativeConstraint(
            _VariableCumulativeEncoding(
                model, jobs, capacity, backend, presence=present, ends=finishes
            )
        )
    else:
        positive = tuple(job for job in jobs if job[1] > 0 and job[2] > 0)
        result = _CumulativeConstraint(_CumulativeEncoding(model, positive, capacity, backend))

    if not supplied_ends:
        return result
    # The load encoder can read a supplied end because the same relation
    # requires consistency. Keep that condition inside any outer guard.
    parts = [result]
    for start, duration, _, flag, end in active:
        equation = model.sum_var([start, model.as_int(duration)]) == end
        parts.append(equation if flag is True else equation.only_if(flag))
    return _group(model, parts)


def _pairwise_no_overlap(model, tasks):
    jobs = []
    parts = []
    for start, duration, _, present, end in tasks:
        duration = model.as_int(duration)
        if duration.lb < 0:
            valid = duration >= 0
            parts.append(valid if present is True else valid.only_if(present))
        if duration.ub <= 0:
            continue
        jobs.append((start, duration, present, end))

    for i, (start, duration, present, end) in enumerate(jobs):
        for other, width, active, finish in jobs[i + 1 :]:
            if (
                start.ub + duration.ub <= other.lb
                or other.ub + width.ub <= start.lb
                or isinstance(present, Literal)
                and active is ~present
            ):
                continue
            choices = [~flag for flag in (present, active) if flag is not True]
            for left, length, right, stop in (
                (start, duration, other, end),
                (other, width, start, finish),
            ):
                if length.lb <= 0:
                    choices.append(length == 0)
                if left.lb + max(1, length.lb) > right.ub:
                    continue
                if length.lb == length.ub:
                    direction = _order_indicator(model, left, right, length.lb)
                elif stop is not None:
                    direction = _order_indicator(model, stop, right)
                else:
                    # The exact precedence is independent of the resource or
                    # presence guard that consumes it.
                    key = ("task_end_order", _Identity(left), _Identity(length), _Identity(right))
                    direction = model.canonical_internal_bool(
                        key, definition=lambda flag: (left + length <= right).iff(flag)
                    )
                if direction is True:
                    break
                if direction is not False:
                    choices.append(direction)
            else:
                parts.append(Clause(model, choices))
    return _group(model, parts)

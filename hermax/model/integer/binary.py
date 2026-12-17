"""Binary-primary integers and on-demand scalar comparison predicates."""

from bisect import bisect_left
from collections.abc import Sequence

from ..expressions import Clause, ClauseGroup, PBExpr, Term
from hermax.encoder._packed import _ModelPBAMOEnc, PBEnc
from hermax.encoder.pbamo import (
    _PreparedStructure,
    _choose_portfolio_prepared,
    EncType as PBAMOEncType,
)
from hermax.internal import _encoding_policy as policy
from hermax.encoder.pb_enc import EncType as PBEncType


class NoOrderThresholds(Sequence):
    """Catch accidental entry into an order-only encoder."""

    def __len__(self):
        raise TypeError("Binary-backed IntVar has no order threshold sequence.")

    def __getitem__(self, index):
        raise TypeError("Binary-backed IntVar has no order threshold sequence.")


def initialize(integer):
    model = integer._model
    width = integer.ub - integer.lb
    integer._binary_primary = True
    integer._binary_view = tuple(model.fresh_internal_bool().id for _ in range(width.bit_length()))
    model._binary_int_bits.update(integer._binary_view)
    # Exclude padded bit patterns. Each zero in the upper bound contributes
    # one lexicographic cut; no domain values or threshold bits are enumerated.
    bits = integer._binary_view
    for i, bit in enumerate(bits):
        if not width & (1 << i):
            model._hard.append(
                (-bit, *(-bits[j] for j in range(i + 1, len(bits)) if width & (1 << j)))
            )


def aligned_power_of_two_slice(integer, divisor, *, remainder, name, force_binary=False):
    """Reuse the offset bits for floor division or modulo by a power of two."""
    if divisor & (divisor - 1) or integer.lb % divisor or not integer._binary_primary:
        return None
    model = integer._model
    cut = divisor.bit_length() - 1
    span = integer.ub - integer.lb
    if remainder:
        bits = integer._binary_view[:cut]
        lower = 0
        upper = min(span, divisor - 1)
    else:
        bits = integer._binary_view[cut:]
        lower = integer.lb >> cut
        upper = integer.ub >> cut
    if lower == upper:
        return model.as_int(lower) if name is None else model.int(name, lower, upper)
    threshold = model._binary_min_domain
    if not force_binary and (threshold is None or upper - lower + 1 < threshold):
        return None
    name = model._reserve_name(name)
    model._reserve_container_name(name)
    # IntVar imports this module to construct its primary representation.
    from ..variables import IntVar

    view = IntVar.__new__(IntVar)
    view._initialize(model, name, lower, upper, NoOrderThresholds(), is_view=True)
    view._binary_primary = True
    view._binary_view = bits
    return view


def as_pbexpr(integer):
    model = integer._model
    return PBExpr(
        model,
        [Term(1 << i, model._dimacs_to_lit(bit)) for i, bit in enumerate(integer._binary_view)],
        integer.lb,
    )


def uses_binary_integer(model, lhs, rhs):
    return bool(model._binary_int_bits) and any(
        term.literal.id in model._binary_int_bits for expr in (lhs, rhs) for term in expr.terms
    )


def extreme_witness(left, right):
    """Enforce left <= right and return a private witness of equality."""
    model = left._model
    a, b = left._binary_view, right._binary_view
    prefix = ()
    rows = []
    for i in reversed(range(len(a))):
        x, y = a[i], b[i]
        q = model.fresh_internal_bool().id
        # While higher bits tie the first differing bit must favor right.
        rows.append((*prefix, -x, y))
        if prefix:
            rows.append((-q, -prefix[0]))
        rows.append((-q, x, -y))
        reverse = ((*prefix, -x, q), (*prefix, y, q))
        if i:
            rows.extend(reverse)
        prefix = (-q,)
    model._hard.extend(rows)
    # Tied winners need not all be selected. Complete the last equivalence
    # only if this pair is later used as an observable equality predicate.
    model._extreme_witnesses[a, b] = q, reverse
    return model._dimacs_to_lit(q)


def equal_relation(left, right, *, negate=False):
    """Compare binary offsets directly when their origins agree."""
    if not (left._binary_primary and right._binary_primary and left.lb == right.lb):
        return None
    model = left._model
    a, b = left._binary_view, right._binary_view
    if model._extreme_witnesses:
        key = (a, b) if (a, b) in model._extreme_witnesses else (b, a)
        match = model._extreme_witnesses.get(key)
        if match is not None:
            q, reverse = match
            if reverse:
                model._hard.extend(reverse)
                model._extreme_witnesses[key] = q, ()
            return ClauseGroup._from_dimacs_trusted(model, [(-q if negate else q,)])
    clauses, differences = [], []
    for i in range(max(len(a), len(b))):
        x = a[i] if i < len(a) else None
        y = b[i] if i < len(b) else None
        if x == y:
            continue
        if x is None or y is None:
            bit = y if x is None else x
            if negate:
                differences.append(bit)
            else:
                clauses.append([-bit])
        elif negate:
            difference = model.fresh_internal_bool()
            d = difference.id
            definition = [[-x, -y, -d], [x, y, -d], [x, -y, d], [-x, y, d]]
            model._register_literal_definition(
                difference, ClauseGroup._from_dimacs_trusted(model, definition)
            )
            differences.append(d)
        else:
            clauses.extend([[-x, y], [x, -y]])
    if negate:
        clauses.append(differences)
    return ClauseGroup._from_dimacs_trusted(model, clauses)


def order_relation(left, right, shift=0, *, indicator=None, tie=None):
    """Encode left <= right + shift directly for aligned binary offsets.

    Each state witnesses that the low bits satisfy the comparison. Only
    implications from the next state are needed: the final state is required
    true and intermediate states are existential, private to this relation.
    Strict comparison starts with a false state instead of a true one.
    With an indicator, both directions are emitted for each state.
    """
    if not (left._binary_primary and right._binary_primary):
        return None
    delta = right.lb + shift - left.lb
    if delta not in (0, -1):
        return None
    model = left._model
    a, b = left._binary_view, right._binary_view
    pairs = [
        (a[i] if i < len(a) else False, b[i] if i < len(b) else False)
        for i in range(max(len(a), len(b)))
    ]
    pairs = [(x, y) for x, y in pairs if x != y]
    if not pairs:
        if tie is not None:
            return tie.iff(indicator)
        if indicator is not None:
            dim = model._lit_to_dimacs(indicator)
            return ClauseGroup._from_dimacs_trusted(model, [(dim if delta == 0 else -dim,)])
        return ClauseGroup._from_dimacs_trusted(model, [] if delta == 0 else [[]])
    clauses = []

    def neg(literal):
        return not literal if isinstance(literal, bool) else -literal

    def emit(*row):
        if any(literal is True for literal in row):
            return
        clauses.append(list(dict.fromkeys(literal for literal in row if literal is not False)))

    # For lexicographic order the next suffix decides equal bit strings.
    state = delta == 0 if tie is None else model._lit_to_dimacs(tie)
    for i, (x, y) in enumerate(pairs):
        if i == len(pairs) - 1:
            out = True if indicator is None else model._lit_to_dimacs(indicator)
        else:
            out = model.fresh_internal_bool().id
        # out -> majority(~x, y, state).
        # When one input is false, its two binary implications subsume
        # the remaining disjunction. This happens at the strict base
        # and on the padded high bits of a shorter right operand.
        if state is False:
            emit(neg(out), neg(x))
            emit(neg(out), y)
        elif y is False:
            emit(neg(out), neg(x))
            emit(neg(out), state)
        else:
            emit(neg(out), neg(x), y)
            emit(neg(out), neg(x), state)
            emit(neg(out), y, state)
        if indicator is not None:
            # When a majority input is fixed, the reverse implication
            # simplifies to the clauses for an AND or an OR.
            if x is False:
                emit(out, neg(y))
                emit(out, neg(state))
            elif state is True:
                emit(out, x)
                emit(out, neg(y))
            else:
                emit(out, x, neg(y))
                emit(out, x, neg(state))
                emit(out, neg(y), neg(state))
        state = out
    return ClauseGroup._from_dimacs_trusted(model, clauses)


def compile_pb(model, lhs, op, rhs):
    """Lower direct arithmetic callers, then use the prepared compiler."""
    return compile_lowered_pb(model, model._lower_hard_pb(lhs), op, model._lower_hard_pb(rhs))


def _mutex_candidate(model, normalized, top):
    """Existing grouped PB encoder, on exact signed mutual-exclusion facts."""

    literals, weights, cmp, bound = normalized.for_batch()
    lits = [model._lit_to_dimacs(lit) for lit in literals]
    groups = model._structure_facts.disjoint_mutex_partition(lits, model._intvar_eq_owner_by_litid)
    if not groups:
        return None
    weights = list(weights)
    by_lit = dict(zip(lits, weights))
    capacity = sum(max(by_lit[lit] for lit in group) for group in groups)
    structure = _PreparedStructure(groups, (), ())
    if (cmp == "<=" and bound >= capacity) or (cmp == "==" and bound >= capacity):
        # Extremal comparisons are exact cheap simplifications, independent
        # of the ordinary encoder's numeric capacity limit.
        if cmp == "<=":
            return _ModelPBAMOEnc._constant_result(top, structure)
        return _ModelPBAMOEnc._auto_eq_prepared(
            lits=lits, weights=weights, bound=bound, top_id=top, structure=structure
        )
    # The existing portfolio deliberately avoids structured PB at high
    # capacities. Never route those cases to the unbounded flat auto path.
    if (
        not _ModelPBAMOEnc._prefer_small_mdd(lits, structure, PBAMOEncType.best, ())
        and _choose_portfolio_prepared(lits, weights, groups, bound, capacity) != "pbamo"
    ):
        return None
    # The grouped route is optional. Bound its coarse state grid before
    # allocating either candidate; large mixed rows keep the native encoder.
    if policy.exceeds_limits(clauses=len(groups) * (min(bound, capacity) + 1)):
        return None
    if cmp == "==":
        if policy.exceeds_limits(states=len(groups) * (bound + 1)):
            return None
        return _ModelPBAMOEnc._encode_grouped_eq(
            lits=lits, weights=weights, groups=groups, bound=bound, top_id=top, emit_amo=False
        )
    return _ModelPBAMOEnc._auto_leq_prepared(
        lits=lits, weights=weights, bound=bound, top_id=top, structure=structure
    )


def compile_lowered_pb(model, lhs, op, rhs, *, normalized=None):
    """Encode binary arithmetic, reusing an existing normalized comparison."""
    # The dispatcher uses this binary lowering service.
    from ..compilation.encoders import _EncoderDispatch
    from .affine import extract_integer_sum

    # Only order thresholds can introduce reusable binary views. For a
    # pure binary/Boolean expression, the existing normalization suffices.
    owners = model._intvar_threshold_owner_by_litid
    if any(term.literal.id in owners for expr in (lhs, rhs) for term in expr.terms):
        affine = extract_integer_sum(model, lhs - rhs)
        if affine is not None:
            lhs = PBExpr(
                model,
                [
                    Term(coefficient * (1 << i), model._dimacs_to_lit(bit))
                    for owner, coefficient in affine.items
                    for i, bit in enumerate(owner._get_binary_view())
                ],
                affine.constant,
            )
            rhs = PBExpr.from_item(0)
            normalized = None  # The Boolean terms have changed.

    if normalized is None:
        normalized = _EncoderDispatch.normalize_comparison(lhs, op, rhs)
    comparator, reduced = normalized.comparator, normalized.reduced
    if reduced.truth is not None:
        return ClauseGroup._from_dimacs_trusted(model, [] if reduced.truth else [[]])
    model._reserve_bound_backend_ids()
    top = model._top_id()
    candidate = _mutex_candidate(model, normalized, top)
    if candidate is not None and not len(candidate.clauses):
        model._semantic.coverage["binary_mutex_comparisons"] += 1
        return model._cnfplus_to_clausegroup(candidate)
    cnf = PBEnc.encode_prepared(
        [model._lit_to_dimacs(lit) for lit in normalized.literals],
        reduced.weights,
        reduced.bound,
        {"<=": "<", ">=": ">", "==": "="}[comparator],
        top,
        PBEncType.bounded,
    )
    path = "bounded"
    if (
        candidate is not None
        and candidate.nv <= cnf.nv
        and len(candidate.clauses) < len(cnf.clauses)
    ):
        cnf, path = candidate, "mutex"
        model._semantic.coverage["binary_mutex_comparisons"] += 1
    model._debug(
        model.DEBUG_COMPILE, f"encode path=binary_int_{path} op={op} clauses={len(cnf.clauses)}"
    )
    return model._cnfplus_to_clausegroup(cnf)


def reify_order(left, right, offset, out):
    """Exact reification of a binary-primary order relation."""
    # The dispatcher uses this binary lowering service.
    from ..compilation.encoders import _EncoderDispatch

    direct = order_relation(left, right, -offset, indicator=out)
    if direct is not None:
        return direct
    model = left._model
    lhs = as_pbexpr(left) + offset
    rhs = as_pbexpr(right)
    normalized = _EncoderDispatch.normalize_comparison(lhs, "<=", rhs)
    groups = []
    for comparison, flag in ((normalized, out), (normalized.complement(), ~out)):
        reduced = comparison.reduced
        if reduced.truth is not None:
            if not reduced.truth:
                groups.append(
                    ClauseGroup._from_dimacs_trusted(model, [(-model._lit_to_dimacs(flag),)])
                )
            continue
        lits, weights, _, bound = comparison.for_batch()
        cnf = PBEnc.encode_prepared(
            [model._lit_to_dimacs(lit) for lit in lits],
            weights,
            bound,
            "<",
            model._top_id(),
            PBEncType.bounded,
            conditions=(model._lit_to_dimacs(flag),),
        )
        groups.append(model._cnfplus_to_clausegroup(cnf))
    return ClauseGroup._from_dimacs_trusted(
        model, [row for group in groups for row in group._enforcement_rows()]
    )


def comparison(integer, tag, value):
    owner = integer._encoding_owner()
    if owner is not integer:
        return comparison(owner, tag, value - integer.lb + owner.lb)
    if tag == "<":
        return ~comparison(integer, ">=", value)
    if tag == "<=":
        return ~comparison(integer, ">=", value + 1)
    if tag == ">":
        return comparison(integer, ">=", value + 1)
    if tag != ">=":
        raise ValueError(f"Unknown comparison tag {tag!r}")
    model = integer._model
    if value <= integer.lb:
        return model._get_bool_constant_literal(True)
    if value > integer.ub:
        return model._get_bool_constant_literal(False)
    key = (tag, value)
    if key in integer._cmp_cache:
        result = integer._cmp_cache[key]
        semantic = getattr(model, "_semantic", None)
        if hasattr(semantic, "register_predicate"):
            semantic.register_predicate(integer, "ge", value, model._lit_to_dimacs(result))
        return result
    predicate = model._predicate_bool(lambda result: result[integer] >= value)
    if integer._binary_comparisons is None:
        integer._binary_comparisons = ({}, [])
    gates, thresholds = integer._binary_comparisons
    bound = value - integer.lb
    state = True
    clauses = []
    # Read the constant from low to high bits. A 1 requires AND with the
    # previous comparison; a 0 requires OR. This uses O(bit width) gates.
    for i, bit_id in enumerate(integer._binary_view):
        bit = model._dimacs_to_lit(bit_id)
        is_and = bool(bound & (1 << i))
        if state is True:
            state = bit if is_and else True
            continue
        # The comparison of the low i+1 bits depends only on this constant
        # suffix. Reuse it across thresholds of the same encoding owner.
        gate_key = (i, bound & ((1 << (i + 1)) - 1))
        if gate_key in gates:
            state = gates[gate_key]
            continue
        # At the highest bit this suffix is unique to the requested
        # threshold. Define the public predicate directly as the final gate.
        out = predicate if i == len(integer._binary_view) - 1 else model.fresh_internal_bool()
        if is_and:
            definition = (
                Clause(model, [~out, bit]),
                Clause(model, [~out, state]),
                Clause(model, [out, ~bit, ~state]),
            )
        else:
            definition = (
                Clause(model, [~bit, out]),
                Clause(model, [~state, out]),
                Clause(model, [~out, bit, state]),
            )
        model._register_literal_definition(out, ClauseGroup(model, definition))
        gates[gate_key] = out
        state = out
    if state is not predicate:
        clauses.extend(model._equiv_literals_group(predicate, state)._enforcement_rows())
    # Link only the nearest requested thresholds. Previously emitted links
    # remain valid when a new threshold is inserted between their endpoints.
    # Post links separately so deferred definitions do not recursively depend
    # on an arbitrarily long threshold chain. Export realizes both endpoints.
    position = bisect_left(thresholds, value)
    if position:
        lower = integer._cmp_cache[">=", thresholds[position - 1]]
        model._hard.append((-predicate.id, lower.id))
    if position < len(thresholds):
        upper = integer._cmp_cache[">=", thresholds[position]]
        model._hard.append((-upper.id, predicate.id))
    if state is not predicate:
        model._register_literal_definition(predicate, ClauseGroup(model, clauses))
    integer._cmp_cache[key] = predicate
    thresholds.insert(position, value)
    semantic = getattr(model, "_semantic", None)
    if hasattr(semantic, "register_predicate"):
        semantic.register_predicate(integer, "ge", value, model._lit_to_dimacs(predicate))
    return predicate


def ladder_ready(integer):
    """Whether all threshold predicates of the binary encoding owner exist."""
    owner = integer._encoding_owner()
    comparisons = owner._binary_comparisons
    return comparisons is not None and len(comparisons[1]) == owner.ub - owner.lb


def materialize_ladder(integer):
    """Complete the shared threshold cache without changing primary encoding."""
    owner = integer._encoding_owner()
    width = owner.ub - owner.lb
    if width and not ladder_ready(owner):
        owner._model._require_compilation("integer threshold ladder materialization")
    if owner._binary_comparisons is None and width >= 7:
        _materialize_dyadic_ladder(owner, width)
        return
    for value in range(owner.lb + 1, owner.ub + 1):
        comparison(owner, ">=", value)


def _materialize_dyadic_ladder(owner, width):
    model = owner._model
    thresholds = range(owner.lb + 1, owner.ub + 1)
    cuts = [
        model._predicate_bool(lambda result, value=value: result[owner] >= value)
        for value in thresholds
    ]
    for offset, above in enumerate(cuts, 1):
        step = offset & -offset
        bit = owner._binary_view[step.bit_length() - 1]
        lower, upper = offset - step, offset + step
        forward = (-above.id, bit)
        reverse = (-bit, above.id)
        if upper <= width:
            forward += (cuts[upper - 1].id,)
        if lower:
            reverse += (-cuts[lower - 1].id,)
        definition = ClauseGroup._from_dimacs_trusted(model, [forward, reverse])
        model._register_literal_definition(above, definition)
    model._hard.extend((-high.id, low.id) for low, high in zip(cuts, cuts[1:]))
    owner._cmp_cache.update(((">=", value), cut) for value, cut in zip(thresholds, cuts))
    owner._binary_comparisons = ({}, thresholds)
    semantic = getattr(model, "_semantic", None)
    if hasattr(semantic, "register_predicate"):
        for value, cut in zip(thresholds, cuts):
            semantic.register_predicate(owner, "ge", value, model._lit_to_dimacs(cut))


def ladder_cost(integer):
    """Upper bound on additional clauses to complete the threshold cache."""
    owner = integer._encoding_owner()
    width = owner.ub - owner.lb
    if ladder_ready(owner):
        return 0
    bits = width.bit_length()
    # Each nontrivial low-bit suffix has one shared three-clause AND/OR.
    # A power-of-two suffix needs no gate. Only the highest-bit predicate
    # requires a separate two-clause alias.
    gates = sum(min(width, (1 << (i + 1)) - 1) - 1 for i in range(1, bits))
    comparisons = owner._binary_comparisons
    if comparisons is None:
        return 3 * width - 1 if width >= 7 else 3 * gates + 2 + width - 1
    existing, thresholds = comparisons
    missing = width - len(thresholds)
    alias = 0 if (">=", owner.lb + (1 << (bits - 1))) in owner._cmp_cache else 2
    # Insertion between two already-requested thresholds can add two links.
    return 3 * (gates - len(existing)) + alias + 2 * missing


def equality(integer, value):
    if value not in integer._eq_lits:
        model = integer._model
        owner = integer._encoding_owner()
        if owner is not integer:
            literal = owner == value - integer.lb + owner.lb
        else:
            literal = model._predicate_bool(lambda result: result[integer] == value)
            atoms = integer._exact_value_atoms(value)
            clauses = [Clause(model, [~literal, atom]) for atom in atoms]
            clauses.append(Clause(model, [literal, *[~atom for atom in atoms]]))
            model._register_literal_definition(literal, ClauseGroup(model, clauses))
        integer._eq_lits[value] = literal
    result = integer._eq_lits[value]
    semantic = getattr(integer._model, "_semantic", None)
    if hasattr(semantic, "register_predicate") and not integer._is_view:
        semantic.register_predicate(integer, "eq", value, integer._model._lit_to_dimacs(result))
    return result

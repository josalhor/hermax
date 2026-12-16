"""Deterministic small-model differential tests for the lazy compiler."""

import itertools
import operator
import os
import random
import traceback

import pytest

from hermax.model import Model
from hermax.model.variables import IntVar


def _expression(model, x, y, kind, name):
    """Build matching symbolic and ordinary Python expressions."""
    if kind == "affine":
        return x + 2 * y, lambda a, b: a + 2 * b
    if kind == "quotient":
        return x // 2, lambda a, b: a // 2
    if kind == "remainder":
        return x % 2, lambda a, b: a % 2
    if kind == "absolute":
        return abs(x), lambda a, b: abs(a)
    if kind == "product_alias":
        return model.scale(model.product(x, y), 1, name=name), lambda a, b: a * b
    if kind == "nvalue":
        return model.scale(model.nvalue([x, y]), 2), lambda a, b: 2 * len({a, b})
    items = model.vector([model.product(x, y), x])
    extreme = min if kind == "min" else max
    return getattr(items, kind)(), lambda a, b: extreme(a * b, a)


_KINDS = ("affine", "quotient", "remainder", "absolute", "product_alias", "nvalue", "min", "max")
_COMPARISONS = (operator.le, operator.ge, operator.eq, operator.ne)


@pytest.mark.parametrize("threshold", [None, 2])
@pytest.mark.parametrize("seed", range(16))
def test_small_symbolic_programs_match_python(monkeypatch, threshold, seed):
    rng = random.Random(seed)
    model = Model()
    model.set_integer_binary_threshold(threshold)
    x, y = model.int("x", -1, 1), model.int("y", -1, 1)
    if seed >= len(_KINDS):
        model.compile()
    flags, predicates = [], []

    def unexpected(*args, **kwargs):
        raise AssertionError("primary bits allocated during symbolic intake")

    with monkeypatch.context() as patch:
        patch.setattr(IntVar, "_allocate_encoding", unexpected)
        for i, kind in enumerate((_KINDS[seed % len(_KINDS)], rng.choice(_KINDS))):
            expr, evaluate = _expression(model, x, y, kind, f"alias_{i}")
            compare, cut = rng.choice(_COMPARISONS), rng.randint(-2, 3)
            flag = model.bool()
            flags.append(flag)
            predicates.append(lambda a, b, f=evaluate, op=compare, k=cut: op(f(a, b), k))
            model &= compare(expr, cut).iff(flag)
        conjunction = rng.choice((False, True))
        model &= (flags[0] & flags[1]) if conjunction else (flags[0] | flags[1])

    # The oracle knows nothing about either encoding or the compiler.
    # Check every projected assignment, not just one satisfying witness.
    model.compile()
    for a, b in itertools.product(range(-1, 2), repeat=2):
        truths = [predicate(a, b) for predicate in predicates]
        expected = all(truths) if conjunction else any(truths)
        result = model.solve(assumptions=[x == a, y == b])
        assert result.ok is expected, (seed, threshold, a, b, truths)
        if expected:
            assert (result[x], result[y]) == (a, b)
        else:
            assert result.status == "unsat"


# Override these for long campaigns or to resume at a different seed range.
_SEED_START = int(os.environ.get("HERMAX_FUZZ_START", "0"))
_SEED_COUNT = int(os.environ.get("HERMAX_FUZZ_SEEDS", "512"))
_SEEDS = range(_SEED_START, _SEED_START + _SEED_COUNT)
_THRESHOLDS = [None, 2, 5]
_OPS = {"le": operator.le, "lt": operator.lt, "ge": operator.ge,
        "gt": operator.gt, "eq": operator.eq, "ne": operator.ne}


def _tree(rng, depth):
    if not depth or rng.randrange(5) == 0:
        return ("var", rng.randrange(3))
    kind = rng.choice(("div", "mod", "scale", "abs", "square", "product",
                       "min", "max", "alias", "count", "distinct"))
    child = _tree(rng, depth - 1)
    if kind in ("div", "mod"):
        return (kind, child, rng.randint(2, 4))
    if kind == "scale":
        return (kind, child, rng.choice((-2, -1, 2)))
    if kind in ("abs", "square", "alias"):
        return (kind, child)
    return (kind, child, _tree(rng, depth - 1))


def _build_tree(m, xs, tree):
    kind, *args = tree
    if kind == "var":
        return xs[args[0]]
    a = _build_tree(m, xs, args[0])
    if kind == "div":
        return m.floor_div(a, args[1])
    if kind == "mod":
        return m.modulo(a, args[1])
    if kind == "scale":
        return m.scale(a, args[1])
    if kind == "abs":
        return m.abs(a)
    if kind == "square":
        return m.product(a, a)
    if kind == "alias":
        return m.scale(a, 1, name=m._reserve_name(None))
    b = _build_tree(m, xs, args[1])
    if kind == "product":
        return m.product(a, b)
    if kind in ("min", "max"):
        return getattr(m, kind)([a, b])
    if kind == "count":
        return m.scale(m.nvalue([a, b]), 2)
    if kind == "distinct":
        return m.scale(m.nvalue([a, b], excluded=(0,)), 2)
    raise AssertionError(tree)


def _eval_tree(tree, values):
    kind, *args = tree
    if kind == "var":
        return values[args[0]]
    a = _eval_tree(args[0], values)
    if kind == "div":
        return a // args[1]
    if kind == "mod":
        return a % args[1]
    if kind == "scale":
        return a * args[1]
    if kind == "abs":
        return abs(a)
    if kind == "square":
        return a * a
    if kind == "alias":
        return a
    b = _eval_tree(args[1], values)
    if kind == "product":
        return a * b
    if kind == "min":
        return min(a, b)
    if kind == "max":
        return max(a, b)
    if kind == "count":
        return 2 * len({a, b})
    if kind == "distinct":
        return 2 * len({a, b} - {0})
    raise AssertionError(tree)


def _predicate(rng, domains, assignments):
    kind = rng.choice(("compare", "compare", "affine", "range", "membership",
                       "different", "equal", "table", "among", "occurrences",
                       "lazy_div", "lazy_mod", "lazy_power", "extreme"))
    if kind == "table":
        return (kind, tuple(sorted(rng.sample(assignments, rng.randint(1, len(assignments))))))
    if kind in ("different", "equal"):
        return (kind, tuple(_tree(rng, 1) for _ in range(3)))
    if kind in ("among", "occurrences"):
        return (kind, tuple(_tree(rng, 1) for _ in range(3)),
                rng.choice((-1, 0, 1)), rng.choice(tuple(_OPS)), rng.randint(0, 3))
    a = _tree(rng, 2)
    if kind == "range":
        lo = rng.randint(-3, 2)
        return (kind, a, lo, lo + rng.randint(0, 4))
    if kind == "membership":
        return (kind, a, tuple(sorted(rng.sample(range(-4, 5), rng.randint(1, 5)))))
    op = rng.choice(tuple(_OPS))
    if kind == "affine":
        weights = tuple(rng.choice((-3, -2, -1, 1, 2, 3)) for _ in range(3))
        return (kind, weights, op, rng.randint(-5, 5))
    if kind == "compare":
        b = _tree(rng, 2)
        return (kind, a, op, b)
    if kind == "extreme":
        return (kind, a, _tree(rng, 1), rng.choice(("min", "max")), op, rng.randint(-4, 4))
    if kind in ("lazy_div", "lazy_mod", "lazy_power"):
        return (kind, a, rng.randint(2, 3), op, rng.randint(-4, 4))
    raise AssertionError(kind)


def _build_predicate(m, xs, spec):
    kind, *args = spec
    if kind == "table":
        return m.table(xs, allowed=args[0])
    if kind in ("different", "equal"):
        items = [_build_tree(m, xs, t) for t in args[0]]
        return (m.vector(items).all_different() if kind == "different"
                else m.all_equal(items))
    if kind in ("among", "occurrences"):
        trees, value, op, cut = args
        items = [_build_tree(m, xs, t) for t in trees]
        expr = (m.among(items, (value, value + 1)) if kind == "among"
                else m.count_equal(items, value))
        return _OPS[op](expr, cut)
    if kind == "affine":
        weights, op, cut = args
        return _OPS[op](sum(w * x for w, x in zip(weights, xs)), cut)
    a = _build_tree(m, xs, args[0])
    if kind == "range":
        return a.in_range(args[1], args[2])
    if kind == "membership":
        return a.is_in(args[1])
    if kind == "compare":
        return _OPS[args[1]](a, _build_tree(m, xs, args[2]))
    if kind == "extreme":
        b = _build_tree(m, xs, args[1])
        return _OPS[args[3]](getattr(m.vector([a, b]), args[2])(), args[4])
    if kind in ("lazy_div", "lazy_mod", "lazy_power"):
        exponent, op, cut = args[1:]
        expr = (a // exponent if kind == "lazy_div" else
                a % exponent if kind == "lazy_mod" else m.power(a, exponent))
        return _OPS[op](expr, cut)
    raise AssertionError(spec)


def _eval_predicate(spec, values):
    kind, *args = spec
    if kind == "table":
        return values in args[0]
    if kind in ("different", "equal"):
        count = len({_eval_tree(t, values) for t in args[0]})
        return count == (3 if kind == "different" else 1)
    if kind in ("among", "occurrences"):
        trees, value, op, cut = args
        allowed = {value, value + 1} if kind == "among" else {value}
        return _OPS[op](sum(_eval_tree(t, values) in allowed for t in trees), cut)
    if kind == "affine":
        weights, op, cut = args
        return _OPS[op](sum(w * v for w, v in zip(weights, values)), cut)
    a = _eval_tree(args[0], values)
    if kind == "range":
        return args[1] <= a <= args[2]
    if kind == "membership":
        return a in args[1]
    if kind == "compare":
        return _OPS[args[1]](a, _eval_tree(args[2], values))
    if kind == "extreme":
        b = _eval_tree(args[1], values)
        return _OPS[args[3]]((min if args[2] == "min" else max)(a, b), args[4])
    if kind in ("lazy_div", "lazy_mod", "lazy_power"):
        exponent, op, cut = args[1:]
        expr = (a // exponent if kind == "lazy_div" else
                a % exponent if kind == "lazy_mod" else a ** exponent)
        return _OPS[op](expr, cut)
    raise AssertionError(spec)


def _program(seed):
    rng = random.Random(seed)
    domains = tuple((lo, lo + rng.randint(1, 3))
                    for lo in (rng.randint(-2, 1) for _ in range(3)))
    assignments = list(itertools.product(*(range(lo, hi + 1) for lo, hi in domains)))
    stages = []
    for _ in range(2):
        a, b = (_predicate(rng, domains, assignments) for _ in range(2))
        stages.append((rng.choice(("hard", "and", "or", "implies", "xor", "negated")), a, b))
    return domains, assignments, stages, rng


def _post_stage(m, xs, stage):
    mode, a, b = stage
    left, right = _build_predicate(m, xs, a), _build_predicate(m, xs, b)
    if mode == "hard":
        m &= left
        m &= right
        return
    p, q = m.bool(), m.bool()
    if mode == "and":
        m &= left.iff(p) & right.iff(q) & p & q
    elif mode == "or":
        m &= left.iff(p)
        m &= right.iff(q)
        m &= p | q
    elif mode == "implies":
        m &= left.iff(p)
        m &= right.only_if(p)
    elif mode == "xor":
        m &= left.iff(p)
        m &= right.iff(q)
        m &= p | q
        m &= ~p | ~q
    elif mode == "negated":
        m &= left.iff(p)
        m &= right.iff(q)
        m &= ~p | ~q
    else:
        raise AssertionError(stage)


def _eval_stage(stage, values):
    mode, a, b = stage
    p, q = _eval_predicate(a, values), _eval_predicate(b, values)
    if mode in ("hard", "and"):
        return p and q
    if mode == "or":
        return p or q
    if mode == "implies":
        return not p or q
    if mode == "xor":
        return p != q
    if mode == "negated":
        return not (p and q)
    raise AssertionError(stage)


def _model(threshold, domains):
    m = Model()
    m.set_integer_binary_threshold(threshold)
    return m, tuple(m.int(f"x{i}", lo, hi) for i, (lo, hi) in enumerate(domains))


def _record_allocations(patch):
    """Record all intake allocation sites without aborting at the first one."""
    sites = {}
    original = IntVar._allocate_encoding

    def observe(*args, **kwargs):
        stack = traceback.extract_stack(limit=24)[:-1]
        # Omit pytest frames and keep compiler call sites for grouping failures.
        key = tuple(f"{frame.filename.split('/hermax/')[-1]}:{frame.lineno} {frame.name}"
                    for frame in stack if "/hermax/model/" in frame.filename)
        sites[key] = sites.get(key, 0) + 1
        return original(*args, **kwargs)

    patch.setattr(IntVar, "_allocate_encoding", observe)
    return sites


def _assert_no_allocations(sites, context):
    assert not sites, (f"{context}\n" + "\n".join(
        f"{count} allocations: " + " -> ".join(site) for site, count in sites.items()))


@pytest.mark.parametrize("threshold", _THRESHOLDS)
@pytest.mark.parametrize("seed", _SEEDS)
def test_generated_intake_does_not_allocate(monkeypatch, threshold, seed):
    domains, _, stages, _ = _program(seed)
    m, xs = _model(threshold, domains)
    sites = {}
    try:
        for i, stage in enumerate(stages):
            if i and seed % 2:
                m.compile()
            with monkeypatch.context() as patch:
                observed = _record_allocations(patch)
                _post_stage(m, xs, stage)
            for site, count in observed.items():
                sites[site] = sites.get(site, 0) + count
        _assert_no_allocations(sites, (seed, threshold, domains, stages))
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", _THRESHOLDS)
@pytest.mark.parametrize("seed", _SEEDS)
def test_generated_sat_matches_truth_table(threshold, seed):
    domains, assignments, stages, _ = _program(seed)
    m, xs = _model(threshold, domains)
    mismatches = []
    try:
        for i, stage in enumerate(stages):
            _post_stage(m, xs, stage)
            if i == 0 and seed % 2 == 0:
                continue
            # Query every projected assignment, including after an incremental
            # solve followed by new permanent constraints.
            m.compile()
            for values in assignments:
                expected = all(_eval_stage(s, values) for s in stages[:i + 1])
                result = m.solve(assumptions=[x == v for x, v in zip(xs, values)])
                if result.ok != expected or (not expected and result.status != "unsat"):
                    mismatches.append((i, values, expected, result.status))
                elif expected and tuple(result[x] for x in xs) != values:
                    mismatches.append((i, values, "decode", tuple(result[x] for x in xs)))
        assert not mismatches, (seed, threshold, domains, stages, mismatches)
    finally:
        m.close_incremental()


def _objective_program(seed):
    domains, assignments, stages, rng = _program(seed)
    numeric = (_tree(rng, 2), rng.randint(1, 4))
    soft = (_predicate(rng, domains, assignments), rng.randint(1, 4))
    return domains, assignments, stages[0], numeric, soft


def _post_objective(m, xs, numeric, soft, tiered):
    tree, weight = numeric
    predicate, penalty = soft
    obj = m.tier_obj if tiered else m.obj
    expr = _build_tree(m, xs, tree)
    # Exercise lazy arithmetic nested in numeric objectives, not only IntVars.
    obj.add(expr // 2 + 256, weight=weight)
    condition = _build_predicate(m, xs, predicate)
    with pytest.warns(FutureWarning):
        if tiered:
            obj.add_soft(condition, weight=penalty, tier=1)
        else:
            obj.add_soft(condition, weight=penalty)


def _objective_cost(numeric, soft, values, tiered):
    tree, weight = numeric
    predicate, penalty = soft
    first = weight * (_eval_tree(tree, values) // 2 + 256)
    second = 0 if _eval_predicate(predicate, values) else penalty
    return (first, second) if tiered else first + second


@pytest.mark.parametrize("threshold", _THRESHOLDS)
@pytest.mark.parametrize("seed", _SEEDS)
def test_generated_objective_intake_does_not_allocate(monkeypatch, threshold, seed):
    domains, _, stage, numeric, soft = _objective_program(seed)
    m, xs = _model(threshold, domains)
    if seed % 2:
        m.compile()
    try:
        with monkeypatch.context() as patch:
            sites = _record_allocations(patch)
            _post_stage(m, xs, stage)
            _post_objective(m, xs, numeric, soft, tiered=bool(seed % 2))
        _assert_no_allocations(sites, (seed, threshold, domains, stage, numeric, soft))
    finally:
        m.close_incremental()


@pytest.mark.parametrize("threshold", _THRESHOLDS)
@pytest.mark.parametrize("seed", _SEEDS)
def test_generated_optimum_matches_enumeration(threshold, seed):
    domains, assignments, stage, numeric, soft = _objective_program(seed)
    tiered = bool(seed % 2)
    m, xs = _model(threshold, domains)
    if tiered:
        m.compile()
    try:
        _post_stage(m, xs, stage)
        _post_objective(m, xs, numeric, soft, tiered)
        feasible = [v for v in assignments if _eval_stage(stage, v)]
        result = m.solve()
        context = (seed, threshold, domains, stage, numeric, soft)
        if not feasible:
            assert result.status == "unsat", context
            return
        expected = min(_objective_cost(numeric, soft, v, tiered) for v in feasible)
        assert result.ok and result.proven, context
        actual = tuple(result.tier_costs) if tiered else result.cost
        assert actual == expected, (context, expected, actual)
        decoded = tuple(result[x] for x in xs)
        assert decoded in feasible, (context, decoded)
        assert _objective_cost(numeric, soft, decoded, tiered) == expected, (context, decoded)
    finally:
        m.close_incremental()

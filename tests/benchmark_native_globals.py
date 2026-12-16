"""Compare native globals and CPMpy's existing Hermax adapter on the same SAT solver.

Run with the local CPMpy checkout on PYTHONPATH. --source-checkout allows the
adapter to inspect a Hermax source tree whose installed metadata is older.
"""

import argparse
from collections import defaultdict
import csv
from itertools import product
from random import Random
from statistics import median
from time import perf_counter

import cpmpy as cp
from cpmpy.solvers.hermax import CPM_hermax
from pysat.solvers import Solver
from hermax.model import Model, STAR


def cases():
    for binary, unsat in product((False, True), repeat=2):
        yield "membership", 8, 63, binary, unsat, None
        yield "among", 12, 31, binary, unsat, tuple(range(4, 20))
        yield "among", 12, 31, binary, unsat, (0, 3, 5, 6, 8, 13, 17, 26)
        yield "inverse", 8, 7, binary, unsat, None
        yield "short_table", 6, 15, binary, unsat, None
        yield "optional_no_overlap", 6, 15, binary, unsat, None
        yield "reservoir", 6, 8, binary, unsat, None
        yield "nvalue", 6, 15, binary, unsat, None
    for unsat in (False, True):
        yield "xor", 24, 1, False, unsat, None


def build(case, variant):
    name, count, upper, binary, unsat, values = case
    if variant == "cpmpy":
        adapter = CPM_hermax()
        model = adapter.her_model
        xs = (
            cp.boolvar(shape=count, name="x")
            if name == "xor"
            else cp.intvar(0, upper, shape=count, name="x")
        )
    else:
        model = Model()
        xs = [model.bool(f"x{i}") for i in range(count)] if name == "xor" else None
    if binary:
        model.set_integer_binary_threshold(2)
    if variant != "cpmpy" and xs is None:
        xs = [model.int(f"x{i}", 0, upper) for i in range(count)]
    actual = adapter.solver_vars(xs) if variant == "cpmpy" else xs
    if name == "optional_no_overlap":
        if variant == "cpmpy":
            present = cp.boolvar(shape=count, name="present")
            adapter.solver_vars(present)
        else:
            present = [model.bool(f"present{i}") for i in range(count)]
    inputs = []
    for item in actual:
        probe = item if name == "xor" else item >= (upper + 1) // 2
        inputs.append(model._lit_to_dimacs(probe))
    initial = model.to_cnf().nv
    begin = perf_counter()

    if name == "membership":
        vals = [*range(12), *range(39, 64)]
        constraints = (
            [cp.InDomain(x, vals) for x in xs]
            if variant == "cpmpy"
            else [x.is_in(vals) for x in xs]
        )
        constraints.append(xs[0] == (20 if unsat else 3))
    elif name == "among":
        count_expr = (
            cp.Among(list(xs), values)
            if variant == "cpmpy"
            else model.among(xs, values, backend=variant)
        )
        constraints = [count_expr == (0 if unsat else count // 2), xs[0] == values[0]]
    elif name == "inverse":
        constraint = (
            cp.Inverse(xs[: count // 2], xs[count // 2 :])
            if variant == "cpmpy"
            else model.inverse(xs[: count // 2], xs[count // 2 :])
        )
        constraints = [constraint, xs[0] == 1, xs[count // 2 + 1] == (1 if unsat else 0)]
    elif name == "short_table":
        rows = [
            tuple(i if (i + j) % 4 == 0 or j == 0 else "*" for j in range(count)) for i in range(10)
        ]
        constraint = (
            cp.ShortTable(xs, rows)
            if variant == "cpmpy"
            else model.short_table(
                xs,
                allowed=[tuple(STAR if value == "*" else value for value in row) for row in rows],
            )
        )
        constraints = [constraint, xs[0] == (14 if unsat else 3)]
    elif name == "xor":
        constraint = cp.Xor(xs) if variant == "cpmpy" else model.xor(xs)
        constraints = [constraint, *(~x for x in xs[: count if unsat else 4])]
    elif name == "optional_no_overlap":
        if variant == "cpmpy":
            constraint = cp.NoOverlapOptional(xs, [2] * count, is_present=present)
        else:
            constraint = model.no_overlap(xs, [2] * count, presence=present)
        constraints = [
            constraint,
            present[0],
            present[1] if unsat else ~present[1],
            xs[0] == 0,
            xs[1] == 0,
        ]
    elif name == "reservoir":
        demands = [2, -2, 1, -1, 1, -1]
        constraint = (
            cp.Reservoir(list(xs), demands, 0, 1)
            if variant == "cpmpy"
            else model.reservoir(xs, demands, 0, 1)
        )
        constraints = [
            constraint,
            xs[0] == (1 if unsat else 0),
            xs[1] == 0,
            *(x == 2 for x in xs[2:]),
        ]
    elif name == "nvalue":
        count_expr = cp.NValue(list(xs)) if variant == "cpmpy" else model.nvalue(xs)
        constraints = [count_expr == (1 if unsat else 3), xs[0] == 0, xs[1] == 1]
    else:
        raise AssertionError(name)

    if variant == "cpmpy":
        adapter.add(constraints)
    else:
        for constraint in constraints:
            model &= constraint
    cnf = model.to_cnf()
    encode_ms = 1000 * (perf_counter() - begin)

    begin = perf_counter()
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        loaded = perf_counter()
        sat = solver.solve()
        solved = perf_counter()
        conflicts = solver.accum_stats()["conflicts"]
    rng = Random(2026)
    up_conflicts, input_inferences = 0, 0
    input_ids = {abs(x) for x in inputs}
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        for _ in range(24):
            assumptions = [x if rng.getrandbits(1) else -x for x in rng.sample(inputs, 3)]
            ok, trail = solver.propagate(assumptions=assumptions)
            up_conflicts += not ok
            if ok:
                input_inferences += sum(abs(x) in input_ids for x in set(trail) - set(assumptions))
    assert sat == (not unsat), (case, variant)
    return dict(
        aux=cnf.nv - initial,
        clauses=len(cnf.clauses),
        literals=sum(map(len, cnf.clauses)),
        encode_ms=encode_ms,
        load_ms=1000 * (loaded - begin),
        sat_ms=1000 * (solved - loaded),
        total_ms=encode_ms + 1000 * (solved - begin),
        conflicts=conflicts,
        up_conflicts=up_conflicts,
        input_inferences=input_inferences,
        pb_terms=len(count_expr.terms)
        if name in ("among", "nvalue") and variant != "cpmpy"
        else "",
    )


def audit_element():
    """Check the public adapter's partial Element behavior after safening."""
    index = cp.intvar(-1, 1, name="element_index")
    result = cp.intvar(7, 8, name="element_result")
    guard = cp.boolvar(name="element_guard")
    equal = cp.Element([1, 2], index) == result
    for constraint, expected in (
        (guard.implies(equal), True),
        (guard == equal, True),
        (~equal, True),
        (equal, False),
    ):
        adapter = CPM_hermax()
        adapter.add([constraint, ~guard, index == -1, result == 7])
        assert adapter.solve() == expected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-checkout", action="store_true")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default="native-globals.csv")
    args = parser.parse_args()
    if args.source_checkout:
        CPM_hermax.supported = staticmethod(lambda: True)
    audit_element()
    rows = []
    for case in cases():
        name, _, _, binary, unsat, values = case
        variants = (
            ("cpmpy", "auto", "threshold", "indicator") if name == "among" else ("cpmpy", "native")
        )
        samples = defaultdict(list)
        for rep in range(args.repeats + 1):
            order = variants[rep % len(variants) :] + variants[: rep % len(variants)]
            for variant in order:
                row = build(case, variant)
                if rep:
                    samples[variant].append(row)
        for variant in variants:
            row = samples[variant][0].copy()
            for field in ("encode_ms", "load_ms", "sat_ms", "total_ms"):
                row[field] = round(median(sample[field] for sample in samples[variant]), 4)
            rows.append(
                dict(
                    global_name=name,
                    binary=binary,
                    unsat=unsat,
                    variant=variant,
                    values=len(values) if values else "",
                    **row,
                )
            )
    with open(args.out, "w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()

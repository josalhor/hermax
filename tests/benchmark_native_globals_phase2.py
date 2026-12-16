"""Measure Phase 2 CNF, projected UP, SAT, and native RC2 workloads."""

from argparse import ArgumentParser
from contextlib import nullcontext
import csv
from itertools import product
from statistics import median
from time import perf_counter
from unittest.mock import patch

from pysat.solvers import Solver

from hermax.model import Model, STAR, sum_expr


def closure(clauses, assumptions):
    assignment = set(assumptions)
    rows = [set(row) for row in clauses]
    while True:
        units = set()
        remainder = []
        for row in rows:
            if row & assignment:
                continue
            row = {lit for lit in row if -lit not in assignment}
            if not row:
                return None
            if len(row) == 1:
                units.update(row)
            else:
                remainder.append(row)
        if not units:
            return assignment
        if any(-lit in units for lit in units):
            return None
        rows = remainder
        assignment |= units


def power_value(model, base, exponent, method):
    if method == "lazy":
        return model.power(base, exponent)
    result = base
    for _ in range(1, exponent):
        result = model.product(result, base)
    return result


def sat_case(name, size, binary, method, unsat):
    model = Model()
    model.set_integer_binary_threshold(2 if binary else None)
    if name == "power":
        x = model.int("x", -(size // 2), size // 2)
        shift = model._lit_to_dimacs(x >= 3)
        low = model._lit_to_dimacs(x <= 4)
        high = model._lit_to_dimacs(x >= 5)
        inputs = {abs(v) for v in (low, high, shift)}
        probes = [[shift], [high]]
        base = model.to_cnf().nv
        begin = perf_counter()
        if method == "direct":
            square = model.power(x, 2)
        else:
            square = model.product(x, x)
        model &= square <= 16
        if unsat:
            model &= x >= 5
    elif name in ("power_variable", "power_arithmetic"):
        x = model.int("base", -2, 2)
        y = model.int("result", -36, 36)
        inputs = {model._lit_to_dimacs(x == 2), model._lit_to_dimacs(y == 32)}
        probes = [[model._lit_to_dimacs(x == 2)]]
        base = model.to_cnf().nv
        begin = perf_counter()
        power = power_value(model, x, 5, method)
        model &= (power + 2 * x if name == "power_arithmetic" else power) == y
        model &= x == 2
        model &= y == (2 if unsat else 36 if name == "power_arithmetic" else 32)
    elif name in ("no_overlap", "mandatory_no_overlap", "cumulative"):
        starts = [model.int(f"start{i}", 0, size) for i in range(8)]
        flags = [model.bool(f"present{i}") for i in range(8)]
        early = [model._lit_to_dimacs(x == 0) for x in starts]
        inputs = {x.id for x in flags} | {abs(x) for x in early}
        probes = [[flags[0].id, early[0], early[1]], [flags[0].id, flags[1].id, early[0], early[1]]]
        base = model.to_cnf().nv
        begin = perf_counter()
        durations = [2, 3, 2, 4, 1, 2, 1, 3]
        if name == "cumulative":
            model &= model.cumulative(
                starts, durations, [1, 2, 1, 3, 1, 2, 1, 1], 3, presence=flags, backend=method
            )
        else:
            model &= model.no_overlap(
                starts,
                durations,
                presence=None if name.startswith("mandatory") else flags,
                backend=method,
            )
        if unsat:
            for flag in flags:
                model &= flag
            if name == "cumulative":
                model &= starts[1] == 0
                model &= starts[3] == 0
            else:
                # The jobs require 18 occupied units, exceeding the imposed horizon.
                for x in starts:
                    model &= x <= 10
    elif name == "circuit":
        edges = [
            (i, j)
            for i in range(size)
            for j in range(size)
            if i != j and (j - i) % size <= min(5, size - 1)
        ]
        arcs = {(i, j): model.bool(f"arc{i}_{j}") for i, j in edges}
        flag = model.bool("circuit")
        inputs = {x.id for x in arcs.values()} | {flag.id}
        steps = [(0, 1), (0, 2), (1, 3)]
        probes = [[arcs[steps[0]].id], [arcs[steps[0]].id, arcs[steps[1]].id]]
        base = model.to_cnf().nv
        begin = perf_counter()
        circuit = model.circuit_arcs((u, v, literal) for (u, v), literal in arcs.items())
        if method == "reified":
            model &= circuit.iff(flag)
            probes = [[flag.id, *row] for row in probes]
        else:
            model &= circuit
        if unsat:
            model &= flag
            model &= arcs[steps[0]]
            model &= arcs[steps[1]]
    elif name == "gcc":
        xs = [model.int(f"x{i}", 0, 3) for i in range(size)]
        fits = [model._lit_to_dimacs(x == 0) for x in xs]
        inputs = {abs(x) for x in fits}
        probes = [[fits[0], fits[1]], [fits[0], fits[1], fits[2]]]
        base = model.to_cnf().nv
        begin = perf_counter()
        model &= model.gcc(xs, [0, 1, 2, 3], [2, 2, 2, size - 6], closed=True)
        if unsat:
            model &= xs[0] == 0
            model &= xs[1] == 0
            model &= xs[2] == 0
    elif name in ("short_table", "short_table_incomparable"):
        xs = [model.int(f"x{i}", 0, size) for i in range(4)]
        eqs = [model._lit_to_dimacs(x == j) for x in xs for j in (0, 1)]
        inputs = {abs(x) for x in eqs}
        probes = [[eqs[0]], [eqs[0], eqs[2]]]
        base = model.to_cnf().nv
        if name == "short_table":
            rows = [(0, 1, STAR, STAR), (1, 0, STAR, STAR)]
            rows += [(i % 2, (i + 1) % 2, i, i) for i in range(size)]
        else:
            rows = [(i % 2, (i + 1) % 2, i, STAR) for i in range(size)]
        begin = perf_counter()
        configure = (
            patch(
                "hermax.model.globals.table.remove_subsumed_rows",
                side_effect=lambda rows, wildcard: rows,
            )
            if method == "flat"
            else nullcontext()
        )
        with configure:
            model &= model.short_table(xs, allowed=rows)
        if unsat:
            model &= xs[0] == 0
            model &= xs[1] == 0
    elif name == "reservoir":
        times = [model.int(f"event{i}", 0, size) for i in range(8)]
        demands = [-2, 2, 1, -1, 2, -2, 1, -1]
        left = [model._lit_to_dimacs(x == 0) for x in times]
        inputs = {abs(lit) for lit in left}
        probes = [[left[0]], [left[0], *(-lit for lit in left[1:])]]
        base = model.to_cnf().nv
        begin = perf_counter()
        if method == "time":
            for tick in range(size + 1):
                level = sum_expr(d * (x <= tick) for x, d in zip(times, demands))
                model &= level >= 0
                model &= level <= 3
        else:
            model &= model.reservoir(times, demands, 0, 3)
        if unsat:
            model &= times[0] == 0
            for time in times[1:]:
                model &= time >= 1
    else:
        raise ValueError(name)
    built = perf_counter()
    cnf = model.to_cnf()
    exported = perf_counter()
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        loaded = perf_counter()
        answer = solver.solve_limited(expect_interrupt=False)
        solved = perf_counter()
        stats = solver.accum_stats()
    initial = closure(cnf.clauses, [])
    inferred, conflicts = 0, 0
    for assumptions in probes:
        implications = closure(cnf.clauses, assumptions)
        if implications is None:
            conflicts += 1
        else:
            inferred += sum(
                abs(lit) in inputs for lit in implications - set(assumptions) - (initial or set())
            )
    assert answer is (not unsat), (name, size, binary, method, unsat, answer)
    return dict(
        vars=cnf.nv,
        aux=cnf.nv - base,
        clauses=len(cnf.clauses),
        literals=sum(map(len, cnf.clauses)),
        projected=inferred,
        root_projected=sum(abs(lit) in inputs for lit in initial or ()),
        up_conflicts=conflicts,
        construct_ms=1000 * (built - begin),
        export_ms=1000 * (exported - built),
        load_ms=1000 * (loaded - exported),
        solve_ms=1000 * (solved - loaded),
        **stats,
    )


def maxsat_case(method, size):
    model = Model()
    model.set_integer_binary_threshold(2)
    starts = [model.int(f"start{i}", 0, 3 + (i % 2)) for i in range(size)]
    flags = [model.bool(f"present{i}") for i in range(size)]
    preference = model.bool("nonoverlap")
    xs = [model.int(f"overhead{i}", 0, 3) for i in range(size)]
    base = model.to_cnf().nv
    begin = perf_counter()
    model &= model.no_overlap(
        starts, [2 + (i % 2) for i in range(size)], presence=flags, backend=method
    ).iff(preference)
    model.obj.set(model.nvalue(xs))
    model.obj.add(~preference, weight=12)
    for i, flag in enumerate(flags):
        model &= (xs[i] == 1 + i % 3).only_if(flag)
        model.obj.add(~flag, weight=2 + i % 4)
    built = perf_counter()
    wcnf = model.to_wcnf()
    exported = perf_counter()
    solved = model.solve(maxsat_backend="rc2", incremental=False)
    end = perf_counter()
    assert solved.ok
    return dict(
        vars=wcnf.nv,
        aux=wcnf.nv - base,
        hard=len(wcnf.hard),
        soft=len(wcnf.soft),
        literals=sum(map(len, wcnf.hard)) + sum(map(len, wcnf.soft)),
        cost=solved.cost,
        construct_ms=1000 * (built - begin),
        export_ms=1000 * (exported - built),
        total_solver_ms=1000 * (end - exported),
    )


def maxsat_power(method, size):
    model = Model()
    model.set_integer_binary_threshold(2)
    xs = [model.int(f"base{i}", -2, 2) for i in range(size)]
    base = model.to_cnf().nv
    begin = perf_counter()
    model &= sum_expr(xs) >= 1
    model.obj.set(sum_expr(power_value(model, x, 5, method) for x in xs))
    built = perf_counter()
    wcnf = model.to_wcnf()
    exported = perf_counter()
    solved = model.solve(maxsat_backend="rc2", incremental=False)
    end = perf_counter()
    assert solved.ok
    return dict(
        vars=wcnf.nv,
        aux=wcnf.nv - base,
        hard=len(wcnf.hard),
        soft=len(wcnf.soft),
        literals=sum(map(len, wcnf.hard)) + sum(map(len, wcnf.soft)),
        cost=solved.cost,
        construct_ms=1000 * (built - begin),
        export_ms=1000 * (exported - built),
        total_solver_ms=1000 * (end - exported),
    )


def repeat(run, args, repeats):
    run(*args)
    rows = [run(*args) for _ in range(repeats)]
    result = rows[0].copy()
    for key in result:
        if key.endswith("_ms"):
            result[key] = round(median(row[key] for row in rows), 4)
    return result


def write_csv(name, rows):
    with open(name, "w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = ArgumentParser()
    parser.add_argument("--out", default="native-globals-phase2")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cases", nargs="+")
    parser.add_argument("--skip-maxsat", action="store_true")
    args = parser.parse_args()
    sat = []
    for name, size, methods in [
        ("power", 64, ("direct", "materialized")),
        ("power_variable", 4, ("lazy", "repeated")),
        ("power_arithmetic", 4, ("lazy", "repeated")),
        ("no_overlap", 15, ("pairwise", "task")),
        ("no_overlap", 80, ("pairwise", "task")),
        ("mandatory_no_overlap", 80, ("pairwise", "task")),
        ("cumulative", 16, ("time", "task")),
        ("cumulative", 80, ("time", "task")),
        ("circuit", 20, ("hard", "reified")),
        ("gcc", 14, ("native",)),
        ("short_table", 32, ("native", "flat")),
        ("short_table_incomparable", 32, ("native", "flat")),
        ("reservoir", 16, ("native", "time")),
        ("reservoir", 80, ("native", "time")),
    ]:
        if args.cases and name not in args.cases:
            continue
        for binary, method, unsat in product((False, True), methods, (False, True)):
            params = name, size, binary, method, unsat
            stats = repeat(sat_case, params, args.repeats)
            sat.append(
                dict(case=name, size=size, binary=binary, method=method, unsat=unsat, **stats)
            )
    write_csv(args.out + "-sat.csv", sat)
    if args.skip_maxsat:
        return
    maxsat = []
    for size, method in product((6, 8), ("pairwise", "task")):
        stats = repeat(maxsat_case, (method, size), args.repeats)
        maxsat.append(dict(case="optional_no_overlap", size=size, method=method, **stats))
    for size in (6, 8):
        assert len({row["cost"] for row in maxsat if row["size"] == size}) == 1
    power_rows = [
        dict(case="power", size=3, method=method, **repeat(maxsat_power, (method, 3), args.repeats))
        for method in ("lazy", "repeated")
    ]
    assert power_rows[0]["cost"] == power_rows[1]["cost"]
    maxsat.extend(power_rows)
    write_csv(args.out + "-maxsat.csv", maxsat)


if __name__ == "__main__":
    main()

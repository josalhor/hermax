"""Measure the pinned CPMpy adapter before and after the Phase 2 patch.

Run twice with the baseline and patched CPMpy checkouts on PYTHONPATH.
"""

from argparse import ArgumentParser
import csv
from itertools import product
from statistics import median
from time import perf_counter

import cpmpy as cp
from cpmpy.solvers.hermax import CPM_hermax
from cpmpy.transformations.get_variables import get_variables
from pysat.solvers import Solver


def fixture(case, scale, unsat):
    if case == "power":
        xs = cp.intvar(-scale, scale, shape=4, name="x")
        constraints = [x**2 <= 16 for x in xs]
        constraints.append(xs[0] == (5 if unsat else 4))
        return constraints
    if case == "division":
        x = cp.intvar(-scale, scale, name="dividend")
        y = cp.intvar(-3, 3, name="divisor")
        guard = cp.boolvar(name="guard")
        return [guard == (cp.Division(x, y) == -2), guard, x == 7, y == (0 if unsat else -3)]
    if case == "ndelement":
        row, col = cp.intvar(-1, scale, shape=2, name="i")
        array = cp.intvar(0, 5, shape=(scale, scale), name="entry")
        gate = cp.boolvar(name="gate")
        value = cp.intvar(0, 7, name="value")
        return [
            gate == (array[row, col] == value),
            row == 0,
            col == (scale if unsat else scale - 1),
            value == 4,
            gate,
        ]
    if case == "nvalue":
        xs = cp.intvar(0, scale, shape=5, name="x")
        return [cp.NValue(xs) <= 1, xs[0] == scale, xs[1] == (0 if unsat else scale)]
    raise ValueError(case)


def measure(case, scale, unsat, binary):
    constraints = fixture(case, scale, unsat)
    adapter = CPM_hermax()
    m = adapter.her_model
    m.set_integer_binary_threshold(2 if binary else None)
    for var in sorted(get_variables(constraints), key=lambda var: var.name):
        adapter.solver_var(var)
    before = m.to_cnf().nv
    start = perf_counter()
    transformed = adapter.transform(constraints)
    flattened = perf_counter()
    for expr in transformed:
        result = adapter._hermax_expr(expr)
        if result is not None:
            m &= result
    posted = perf_counter()
    cnf = m.to_cnf()
    exported = perf_counter()
    with Solver(name="g4", bootstrap_with=cnf.clauses) as solver:
        loaded = perf_counter()
        sat = solver.solve()
        solved = perf_counter()
        stats = solver.accum_stats()
    assert sat == (not unsat), (case, scale, unsat, binary)
    return dict(
        vars=cnf.nv,
        aux=cnf.nv - before,
        clauses=len(cnf.clauses),
        literals=sum(map(len, cnf.clauses)),
        flat=len(transformed),
        transform_ms=1000 * (flattened - start),
        construct_ms=1000 * (posted - flattened),
        export_ms=1000 * (exported - posted),
        load_ms=1000 * (loaded - exported),
        solve_ms=1000 * (solved - loaded),
        **stats,
    )


def main():
    parser = ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--variant", choices=("master", "handoff"), required=True)
    parser.add_argument("--source-checkout", action="store_true")
    args = parser.parse_args()
    if args.source_checkout:
        CPM_hermax.supported = staticmethod(lambda: True)
    rows = []
    for case, scale in (
        ("power", 14),
        ("division", 9),
        ("ndelement", 3),
        ("ndelement", 7),
        ("nvalue", 15),
    ):
        for binary, unsat in product((False, True), repeat=2):
            samples = [measure(case, scale, unsat, binary) for _ in range(4)][1:]
            row = samples[0].copy()
            for key in row:
                if key.endswith("_ms"):
                    row[key] = round(median(sample[key] for sample in samples), 4)
            rows.append(
                dict(variant=args.variant, case=case, size=scale, binary=binary, unsat=unsat, **row)
            )
    with open(args.out, "w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()

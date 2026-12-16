"""Benchmark model incremental counts versus native ITotalizer.

Run from an environment with the current Hermax Python and native modules:
    python tests/benchmark_incremental_count.py
Times are medians, in ms. No solver calls are included.
"""

import argparse
from statistics import median
from time import perf_counter


def model(n, ranks, extensions):
    from hermax.model import Model

    m = Model()
    xs = m.bool_vector("x", n)
    start = perf_counter()
    c = m.count(xs)
    c.threshold(ranks[0])
    m.compile()
    initial = perf_counter() - start
    before = len(m._hard)
    top = m._top_id()
    start = perf_counter()
    for rank in ranks[1:]:
        c.threshold(rank)
        m.compile()
    for _ in range(extensions):
        c = c.extend([m.bool()])
        c.threshold(ranks[-1])
        m.compile()
    elapsed = perf_counter() - start
    return (
        initial,
        elapsed,
        len(m._hard),
        m._top_id() - n - extensions,
        len(m._hard) - before,
        m._top_id() - top - extensions,
    )


def native(n, ranks, extensions):
    from hermax.encoder._packed import ITotalizer

    start = perf_counter()
    with ITotalizer(lits=range(1, n + 1), ubound=ranks[0] - 1, top_id=n) as t:
        initial = perf_counter() - start
        before = len(t.cnf.clauses)
        top = t.top_id
        start = perf_counter()
        for rank in ranks[1:]:
            t.increase(ubound=rank - 1)
        for _ in range(extensions):
            t.extend([t.top_id + 1], ubound=ranks[-1] - 1)
        elapsed = perf_counter() - start
        return (
            initial,
            elapsed,
            len(t.cnf.clauses),
            t.top_id - n - extensions,
            len(t.cnf.clauses) - before,
            t.top_id - top - extensions,
        )


def exact(n, ranks, extensions):
    from hermax.encoder import ExactTotalizerPool

    start = perf_counter()
    pool = ExactTotalizerPool()
    count = pool.count(range(1, n + 1))
    delta = count.thresholds([ranks[0]], top_id=n)
    initial = perf_counter() - start
    before = clauses = len(delta.clauses)
    top = first_top = delta.top_id
    start = perf_counter()
    for rank in ranks[1:]:
        delta = count.thresholds([rank], top_id=top)
        clauses += len(delta.clauses)
        top = delta.top_id
    for _ in range(extensions):
        count = count.extend([top + 1])
        delta = count.thresholds([ranks[-1]], top_id=top + 1)
        clauses += len(delta.clauses)
        top = delta.top_id
    elapsed = perf_counter() - start
    return (
        initial,
        elapsed,
        clauses,
        top - n - extensions,
        clauses - before,
        top - first_top - extensions,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 5000])
    parser.add_argument("--native-only", action="store_true")
    args = parser.parse_args()
    import hermax_pycard

    print("native module:", hermax_pycard.__file__)
    print(
        "n,workload,encoder,initial_ms,update_ms,total_clauses,total_aux,delta_clauses,delta_aux",
        flush=True,
    )
    for n in args.sizes:
        if n < 32:
            raise ValueError("sizes must be at least 32")
        workloads = [("grow", [1, 2, 4, 8, 16, 32], 0), ("extend", [8], 50)]
        if n <= 1000:
            workloads += [("middle", [n // 2], 0), ("near_end", [n - 1], 0)]
        for label, ranks, extensions in workloads:
            implementations = [("native_atmost", native), ("native_exact_sparse", exact)]
            if not args.native_only:
                implementations.insert(0, ("model_exact", model))
            for name, fn in implementations:
                runs = [fn(n, ranks, extensions) for _ in range(args.repeats)]
                metrics = [median(r[i] for r in runs) * 1000 for i in range(2)]
                print(
                    n,
                    label,
                    name,
                    *(f"{v:.3f}" for v in metrics),
                    *runs[-1][2:],
                    sep=",",
                    flush=True,
                )


if __name__ == "__main__":
    main()

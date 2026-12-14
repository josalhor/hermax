"""Bounded dual equality projection (row-space certificates).

Given A*x + B*y = b, eliminate analysis-only atoms y by finding multipliers
lambda with lambda^T B = 0. The number of multiplier variables is the number
of source equations, rather than the number of literal/indicator atoms.
No solver, new SAT variables, or case splitting. Original equations remain.
"""

from .engine import *
from math import lcm


def project_equalities(
    rows, internal, *, work_limit=400000, support_cap=128, bits=128, output_cap=16
):
    rows = [r for r in rows if r.eq]
    internal = set(internal)
    columns = defaultdict(list)
    work = 0
    basis = {}
    skipped = 0
    for k, r in enumerate(rows):
        work += len(r.a)
        if work > work_limit:
            return [], dict(work=work, exhausted=True, skipped=0)
        for i, v in r.a:
            if i in internal:
                columns[i].append((k, v))

    def bounded(a):
        return len(a) <= support_cap and all(abs(v).bit_length() <= bits for _, v in a)

    for i, c in sorted(columns.items(), key=lambda z: (len(z[1]), z[0])):
        a = Row.make(c, 0, 0).a
        while a:
            p, v = a[0]
            if p not in basis:
                if bounded(a):
                    basis[p] = a
                else:
                    skipped += 1
                break
            q = basis[p]
            b = q[0][1]
            work += len(a) + len(q)
            if work > work_limit:
                return [], dict(work=work, exhausted=True, skipped=skipped)
            a = Row.make([(j, w * b) for j, w in a] + [(j, -w * v) for j, w in q], 0, 0).a
            if not bounded(a):
                skipped += 1
                break
    free = [i for i in range(len(rows)) if i not in basis]
    out = []
    seen = set()
    for f in free[:output_cap]:
        weights = {f: Fraction(1)}
        valid = True
        for i, q in sorted(basis.items(), reverse=True):
            work += len(q)
            if work > work_limit:
                return out, dict(work=work, exhausted=True, skipped=skipped, free=len(free))
            v = -sum((weights.get(j, 0) * b for j, b in q[1:]), Fraction(0)) / q[0][1]
            if v:
                if max(v.numerator.bit_length(), v.denominator.bit_length()) > bits:
                    valid = False
                    break
                weights[i] = v
        if not valid:
            continue
        mul = lcm(*(x.denominator for x in weights.values()))
        if mul.bit_length() > bits:
            continue
        lam = {k: int(w * mul) for k, w in weights.items()}
        a = defaultdict(int)
        b = 0
        for k, w in lam.items():
            r = rows[k]
            work += len(r.a)
            if work > work_limit:
                return out, dict(work=work, exhausted=True, skipped=skipped, free=len(free))
            for i, v in r.a:
                a[i] += w * v
            b += w * r.lo
        a = coeff(a)
        # Critical: verify cancellation even if incomplete elimination skipped columns.
        if any(i in internal for i, v in a):
            continue
        r = Row.make(a, b, b)
        if not r.a and r.holds([]):
            continue
        if r not in seen:
            out.append((r, lam))
            seen.add(r)
    return out, dict(work=work, exhausted=False, skipped=skipped, free=len(free))


if __name__ == "__main__":
    from fixtures import eq, csvout
    import time, itertools, random, json

    out = []
    for n, last in [(3, 0), (5, 1), (12, 4), (27, 5), (40, 12), (100, 12)]:
        m = n + 2
        h = (n + 1) * m
        B = lambda k, i: k * (n + 1) + i
        S = lambda k: h + k
        ds = [Domain(0, 1)] * h + [Domain(0, n)] * m
        ds[S(m - 1)] = Domain(last, last)
        for i in range(n + 1):
            ds[B(m - 1, i)] = Domain(int(i == last), int(i == last))
        rows = [eq([(B(k, i), 1) for i in range(n + 1)], 1) for k in range(m)]
        rows += [eq([(S(k), 1)] + [(B(k, i), -i) for i in range(1, n + 1)], 0) for k in range(m)]
        rows += [eq([(B(k, i), 1) for k in range(m)] + [(S(i), -1)], 0) for i in range(n + 1)]
        t = time.process_time()
        projections, stats = project_equalities(rows, range(h), work_limit=600000, support_cap=128)
        project_ms = (time.process_time() - t) * 1000
        # All new facts fed into the same row engine, with global algebra disabled for this demonstration.
        # Only the small semantic integer fragment is analyzed here, not all original indicator rows.
        # This is a conservative abstraction: other original constraints are still retained by the compiler.
        e = Engine(ds[h:], graph=False, algebra=True, eq_support=128, work=400000)
        for r, l in projections:
            e.learn(Row.make([(i - h, a) for i, a in r.a], r.lo, r.hi))
        e.saturate()
        q1 = e.ask(eq({i: 1 for i in range(n + 1)}, m))
        q2 = e.ask(eq({i: i - 1 for i in range(n + 1)}, last))
        out.append(
            dict(
                n=n,
                last=last,
                mode="dual_projection",
                input_atoms=len(ds),
                rows=len(rows),
                projected_rows=len(projections),
                count_conservation=q1,
                value_conservation=q2,
                domain_before=sum(x.size for x in ds[h:]),
                domain_after=sum(x.size for x in e.d),
                project_cpu_ms=round(project_ms, 4),
                total_cpu_ms=round((time.process_time() - t) * 1000, 4),
                work=stats["work"],
                budget_exhausted=stats["exhausted"],
                derived=[str(r) for r, l in projections],
            )
        )
        print(
            n,
            len(projections),
            q1,
            q2,
            "values",
            sum(x.size for x in ds[h:]),
            sum(x.size for x in e.d),
            "work",
            stats,
            "ms",
            project_ms,
        )
    csvout("projection.csv", out)
    # Independent exhaustive checks, including early stops and incomplete column elimination.
    rng = random.Random(511)
    c = Counter()
    for k in range(1200):
        n = rng.randrange(2, 7)
        worlds = list(itertools.product(range(-1, 2), repeat=n))
        w = rng.choice(worlds)
        rows = []
        for j in range(rng.randrange(1, 10)):
            a = {
                i: rng.choice([-3, -2, -1, 1, 2, 3])
                for i in rng.sample(range(n), rng.randrange(1, n + 1))
            }
            v = sum(w[i] * x for i, x in a.items())
            rows.append(eq(a, v))
        internal = rng.sample(range(n), rng.randrange(n))
        proj, stats = project_equalities(
            rows, internal, work_limit=[20, 200, 100000][k % 3], support_cap=[3, 8, 128][k % 3]
        )
        good = [x for x in worlds if all(r.holds(x) for r in rows)]
        for r, lam in proj:
            assert all(i not in internal for i, v in r.a)
            assert all(r.holds(w) for w in good)
            c["derived_rows"] += 1
            c["model_checks"] += len(good)
        c["instances"] += 1
        c["worlds_examined"] += len(worlds)
        c["budget_exits"] += stats["exhausted"]
    print(json.dumps(c, indent=2))

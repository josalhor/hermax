"""Saving and loading the complete CoreTrail state."""

import itertools
import os
import random
import struct
import threading
import time
import zlib

import pytest

pytest.importorskip("hermax.core.coretrail_native")

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.incremental import CoreTrail
from tests.isolated_runner import run_isolated


def reload(solver, path):
    """Return a loaded copy; saving the copy must reproduce the same bytes."""
    solver.save(path)
    first = path.read_bytes()
    copy = CoreTrail.load(path)
    copy.save(path)
    assert path.read_bytes() == first
    assert type(copy) is CoreTrail
    assert copy.num_vars == solver.num_vars
    assert copy.get_status() == solver.get_status()
    if is_feasible(solver.get_status()):
        assert copy.get_model() == solver.get_model()
        assert copy.get_cost() == solver.get_cost()
        assert type(copy.get_cost()) is type(solver.get_cost())
    return copy


def brute_force(n, hard, soft, assumptions):
    best = None
    for bits in itertools.product((-1, 1), repeat=n):
        model = {i * b for i, b in enumerate(bits, 1)}
        if all(l in model for l in assumptions) and all(any(l in model for l in c) for c in hard):
            cost = sum(w for l, w in soft.items() if l not in model)
            best = cost if best is None else min(best, cost)
    return best


def check(solver, n, hard, soft, assumptions):
    expected = brute_force(n, hard, soft, assumptions)
    ok = solver.solve(assumptions=assumptions)
    if expected is None:
        assert not ok and solver.get_status() == SolveStatus.UNSAT
        return
    assert ok and solver.get_status() == SolveStatus.OPTIMUM
    assert solver.get_cost() == pytest.approx(expected)
    model = set(solver.get_model())
    assert set(assumptions) <= model
    assert all(any(l in model for l in c) for c in hard)
    assert sum(w for l, w in soft.items() if l not in model) == pytest.approx(expected)


@pytest.mark.parametrize("seed", range(40))
def test_random_incremental_sequence_with_reload_between_steps(seed, tmp_path):
    rng = random.Random(seed)
    n = 8
    weight = (lambda: rng.randint(1, 9)) if seed % 2 else (lambda: rng.choice([0.5, 1.25, 2, 3]))
    solver, hard, soft = CoreTrail(), [], {}
    path = tmp_path / "state"
    for _ in range(12):
        for _ in range(rng.randint(0, 3)):
            clause = [v * rng.choice((-1, 1)) for v in rng.sample(range(1, n + 1), 3)]
            hard.append(clause)
            solver.add_clause(clause)
        for _ in range(rng.randint(0, 4)):
            lit = rng.randint(1, n) * rng.choice((-1, 1))
            soft[lit] = 0 if rng.random() < 0.2 else weight()
            solver.set_soft(lit, soft[lit])
        # Between changes and solve: pending clauses and weights.
        copy = reload(solver, path)
        solver.close()
        solver = copy
        assumptions = [
            v * rng.choice((-1, 1)) for v in rng.sample(range(1, n + 1), rng.randint(0, 2))
        ]
        check(solver, n, hard, soft, assumptions)
        copy = reload(solver, path)
        solver.close()
        solver = copy
    solver.close()


def assignment_problem(seed, jobs, slots, density):
    """Weighted slot assignment with conflicting jobs."""
    rng = random.Random(seed)
    x = lambda j, s: j * slots + s + 1
    solver = CoreTrail()
    hard, soft = [], {}
    for j in range(jobs):
        hard.append([x(j, s) for s in range(slots)])
        hard += [[-x(j, a), -x(j, b)] for a, b in itertools.combinations(range(slots), 2)]
    for i, j in itertools.combinations(range(jobs), 2):
        if rng.random() < density:
            hard += [[-x(i, s), -x(j, s)] for s in range(slots)]
    for v in range(1, jobs * slots + 1):
        soft[-v] = rng.randint(1, 10)
    for clause in hard:
        solver.add_clause(clause)
    for lit, w in soft.items():
        solver.set_soft(lit, w)
    return solver, hard, soft


@pytest.mark.parametrize("seed", range(4))
def test_paused_optimization_resumes_in_every_reloaded_solver(seed, tmp_path):
    reference, hard, soft = assignment_problem(seed, 24, 5, 0.2)
    assert reference.solve()
    optimum = reference.get_cost()
    reference.close()

    solver, _, _ = assignment_problem(seed, 24, 5, 0.2)
    pauses = 0
    best = None
    for step in range(200):
        # Growing slices: many early pauses, and guaranteed progress.
        solver.solve(time_limit=0.002 * 1.15**step)
        status = solver.get_status()
        if status == SolveStatus.OPTIMUM:
            break
        assert status in (SolveStatus.INTERRUPTED, SolveStatus.INTERRUPTED_SAT)
        pauses += 1
        if status == SolveStatus.INTERRUPTED_SAT:
            # The incumbent survives the reload, so the cost never gets worse.
            assert best is None or solver.get_cost() <= best
            best = solver.get_cost()
        copy = reload(solver, tmp_path / "state")
        solver.close()
        solver = copy
    assert pauses > 0
    assert solver.get_status() == SolveStatus.OPTIMUM
    assert solver.get_cost() == optimum
    model = set(solver.get_model())
    assert all(any(l in model for l in c) for c in hard)
    assert sum(w for l, w in soft.items() if l not in model) == optimum
    solver.close()


@pytest.mark.parametrize("interrupted", [False, True])
def test_assumptions_are_not_kept_after_reload(interrupted, tmp_path):
    # Assuming a costly slot for job 0 makes the optimum strictly worse.
    solver, hard, soft = assignment_problem(3, 24, 5, 0.2)
    lit = max(range(1, 6), key=lambda v: soft[-v])
    assert solver.solve()
    free = solver.get_cost()
    assert solver.solve(assumptions=[lit])
    constrained = solver.get_cost()
    assert constrained > free
    solver.close()

    solver, _, _ = assignment_problem(3, 24, 5, 0.2)
    if interrupted:
        solver.solve(assumptions=[lit], time_limit=0.003)
        assert solver.get_status() in (SolveStatus.INTERRUPTED, SolveStatus.INTERRUPTED_SAT)
    else:
        assert solver.solve(assumptions=[lit])
    path = tmp_path / "state"
    solver.save(path)
    for assumptions, expected in (([], free), ([lit], constrained), ([-lit], free)):
        copy = CoreTrail.load(path)
        assert copy.solve(assumptions=assumptions)
        assert copy.get_status() == SolveStatus.OPTIMUM
        assert copy.get_cost() == expected
        assert set(assumptions) <= set(copy.get_model())
        # And the reverse switch on the same loaded solver.
        assert copy.solve(assumptions=[lit]) and copy.get_cost() == constrained
        assert copy.solve() and copy.get_cost() == free


def test_new_objective_after_reload(tmp_path):
    # Solve, reload later, forbid part of the solution, stay close to it.
    solver, hard, soft = assignment_problem(1, 20, 5, 0.2)
    assert solver.solve()
    old = solver.get_model()
    solver = reload(solver, tmp_path / "state")
    chosen = [l for l in old if l > 0][:2]
    fresh = CoreTrail()
    for clause in hard:
        fresh.add_clause(clause)
    for lit in soft:
        solver.set_soft(lit, 0)
    for target in (solver, fresh):
        for lit in chosen:
            target.add_clause([-lit])
        for lit in old:
            target.set_soft(lit, 1)
        assert target.solve()
    assert solver.get_cost() == fresh.get_cost() > 0


def test_original_solver_is_unaffected_and_independent(tmp_path):
    solver = CoreTrail()
    solver.add_clause([1, 2])
    solver.set_soft(-1, 3)
    solver.set_soft(-2, 1)
    assert solver.solve() and solver.get_cost() == 1
    copy = reload(solver, tmp_path / "state")
    solver.add_clause([-2])
    assert solver.solve() and solver.get_cost() == 3
    assert copy.get_cost() == 1
    solver.close()
    copy.add_clause([-1])
    assert copy.solve() and copy.get_cost() == 1
    assert copy.new_var() == 3


def test_empty_and_unsat_states(tmp_path):
    path = tmp_path / "state"
    copy = reload(CoreTrail(), path)
    assert copy.get_status() == SolveStatus.UNKNOWN
    copy.add_clause([1])
    copy.add_clause([-1])
    assert not copy.solve()
    copy = reload(copy, path)
    assert copy.get_status() == SolveStatus.UNSAT
    copy.set_soft(2, 1)
    assert not copy.solve()


def _load_and_resume(path):
    solver = CoreTrail.load(path)
    assert solver.get_cost() == 2
    solver.add_clause([-2])
    assert solver.solve()
    assert solver.get_cost() == 3


def test_load_in_another_process(tmp_path):
    path = tmp_path / "state"
    solver = CoreTrail()
    solver.add_clause([1, 2])
    solver.set_soft(-1, 3)
    solver.set_soft(-2, 2)
    solver.solve()
    solver.save(str(path))
    run_isolated(_load_and_resume, str(path), timeout=30)


def test_damaged_files_are_rejected(tmp_path):
    path = tmp_path / "state"
    solver, _, _ = assignment_problem(0, 6, 3, 0.2)
    solver.solve()
    solver.save(path)
    data = path.read_bytes()
    bad = tmp_path / "bad"
    for content in (b"", b"hello", data[:10], data[:-1], data + b"x", b"X" + data[1:]):
        bad.write_bytes(content)
        with pytest.raises(ValueError):
            CoreTrail.load(bad)
    for position in range(0, len(data), max(1, len(data) // 50)):
        flipped = bytearray(data)
        flipped[position] ^= 0x40
        bad.write_bytes(flipped)
        with pytest.raises(ValueError):
            CoreTrail.load(bad)


def test_reader_stays_in_bounds_when_the_checksum_is_valid(tmp_path):
    solver, _, _ = assignment_problem(0, 4, 3, 0.3)
    solver.solve()
    path = tmp_path / "state"
    solver.save(path)
    body = path.read_bytes()[:-4]

    def load(content):
        path.write_bytes(content + struct.pack("<I", zlib.crc32(content)))
        return CoreTrail.load(path)

    assert load(body).get_cost() == solver.get_cost()
    for size in range(0, len(body), max(1, len(body) // 300)):
        with pytest.raises(ValueError):
            load(body[:size])
    with pytest.raises(ValueError):
        load(body + b"\0")
    with pytest.raises(ValueError, match="version"):
        load(body[:8] + struct.pack("<I", 999) + body[12:])


def test_io_errors(tmp_path):
    solver = CoreTrail()
    solver.add_clause([1])
    with pytest.raises(FileNotFoundError) as error:
        CoreTrail.load(tmp_path / "missing")
    assert os.fspath(error.value.filename) == str(tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        solver.save(tmp_path / "no" / "such" / "directory")
    with pytest.raises((TypeError, ValueError)):
        solver.save(3)
    with pytest.raises(ValueError):
        solver.save("a\0b")
    # The state is written, but cannot replace a directory.
    (tmp_path / "directory").mkdir()
    with pytest.raises(OSError):
        solver.save(tmp_path / "directory")
    assert os.listdir(tmp_path) == ["directory"]
    assert solver.solve()


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs resource limits")
def test_full_disk_keeps_the_existing_file(tmp_path):
    import resource
    import signal

    path = tmp_path / "state"
    solver, _, _ = assignment_problem(0, 24, 5, 0.2)
    solver.save(path)
    before = path.read_bytes()
    solver.solve()
    old_handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    old_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (1000, old_limit[1]))
        with pytest.raises(OSError):
            solver.save(path)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old_limit)
        signal.signal(signal.SIGXFSZ, old_handler)
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["state"]


def test_paths(tmp_path):
    solver = CoreTrail()
    solver.add_clause([1])
    path = tmp_path / "estat \u00e7\u6f22.bin"
    solver.save(str(path))
    solver.save(os.fsencode(path))
    assert CoreTrail.load(path).solve()
    if os.name == "posix":
        link = tmp_path / "link"
        link.symlink_to(path)
        solver.add_clause([2])
        solver.save(link)
        assert link.is_symlink()
        assert CoreTrail.load(path).num_vars == 2


@pytest.mark.parametrize("change", ["new_var", "same_weight"])
def test_unchanged_query_forgets_the_result_but_keeps_the_pause(change, tmp_path):
    solver, _, soft = assignment_problem(1, 24, 5, 0.2)
    solver.solve(time_limit=0.05)
    assert solver.get_status() == SolveStatus.INTERRUPTED_SAT
    incumbent = solver.get_cost()
    num_vars = solver.num_vars
    if change == "new_var":
        assert solver.new_var() == num_vars + 1
    else:
        solver.set_soft(-1, soft[-1])
    assert solver.get_status() == SolveStatus.UNKNOWN
    with pytest.raises(RuntimeError):
        solver.get_cost()
    with pytest.raises(RuntimeError):
        solver.get_model()
    solver = reload(solver, tmp_path / "state")
    # A new query would have lost the incumbent; 1 us is too short to find one.
    solver.solve(time_limit=1e-6)
    assert solver.get_status() == SolveStatus.INTERRUPTED_SAT
    assert solver.get_cost() <= incumbent
    model = solver.get_model()
    assert [abs(l) for l in model] == list(range(1, solver.num_vars + 1))
    if change == "new_var":
        assert model[-1] == -(num_vars + 1)
        assert solver.val(num_vars + 1) == -1 and solver.val(-num_vars - 1) == 1


def test_variable_count_never_collides_with_internal_variables(tmp_path):
    # The multi-literal core creates internal variables before 'extra' exists.
    solver = CoreTrail()
    solver.add_clause([-1, -2, -3])
    for lit in (1, 2, 3):
        solver.set_soft(lit, 1)
    assert solver.solve() and solver.get_cost() == 1
    solver = reload(solver, tmp_path / "state")
    extra = [solver.new_var() for _ in range(6)]
    assert extra == list(range(4, 10))
    for polarity in itertools.product((-1, 1), repeat=6):
        assumptions = [v * p for v, p in zip(extra, polarity)]
        assert solver.solve(assumptions=assumptions)
        assert solver.get_cost() == 1
        assert set(assumptions) <= set(solver.get_model())


def test_save_rejects_closed_and_running_solver(tmp_path):
    solver = CoreTrail()
    solver.close()
    with pytest.raises(RuntimeError, match="closed"):
        solver.save(tmp_path / "state")

    # Pigeonhole: runs until the time limit.
    solver = CoreTrail()
    x = lambda p, h: p * 11 + h + 1
    for p in range(12):
        solver.add_clause([x(p, h) for h in range(11)])
    for h in range(11):
        for p, q in itertools.combinations(range(12), 2):
            solver.add_clause([-x(p, h), -x(q, h)])
    native = solver.solver
    thread = threading.Thread(target=lambda: native.solve(time_limit=1.0))
    thread.start()
    time.sleep(0.3)  # let the solve start
    with pytest.raises(RuntimeError, match="during solve"):
        native.save(tmp_path / "state")
    thread.join()
    solver.save(tmp_path / "state")


def test_other_threads_cannot_use_the_solver_during_solve(tmp_path):
    solver = CoreTrail()

    def x(p, h):
        return 11 * p + h + 1

    for p in range(12):
        solver.add_clause([x(p, h) for h in range(11)])
    for h in range(11):
        for p, q in itertools.combinations(range(12), 2):
            solver.add_clause([-x(p, h), -x(q, h)])
    native = solver.solver
    thread = threading.Thread(target=lambda: native.solve(time_limit=30.0))
    thread.start()
    time.sleep(0.3)  # let the solve start
    calls = [
        lambda: native.add_clause([1]),
        lambda: native.add_clause([1, 2], 3),
        lambda: native.set_soft(1, 1),
        lambda: native.add_soft_unit(1, 1),
        lambda: native.new_var(),
        lambda: native.reserve_vars(1000),
        lambda: native.flush(),
        lambda: native.solve(),
        lambda: native.get_model(),
        lambda: native.get_cost(),
        lambda: native.val(1),
        lambda: native.save(tmp_path / "state"),
        lambda: solver.close(),
    ]
    try:
        for call in calls:
            with pytest.raises(RuntimeError, match="during solve"):
                call()
        assert thread.is_alive()
        assert native.num_vars() == 132
        native.get_status()
    finally:
        native.request_stop()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert solver.get_status() == SolveStatus.INTERRUPTED
    # The rejected calls changed nothing, and the solver works again.
    assert solver.num_vars == 132
    solver.add_clause([1])
    solver.close()

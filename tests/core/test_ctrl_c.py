"""Ctrl-C behaves the same for every solver.

``solve()`` raises ``KeyboardInterrupt``, the status and any model stay
available, and the solver can be used again.
"""

from __future__ import annotations

import importlib
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.core.ipamir_subprocess_replay_base import OneShotSubprocessReplaySolverBase
from tests.isolated_runner import probe_command

pytestmark = pytest.mark.skipif(os.name == "nt", reason="delivers POSIX signals")

# Solvers that stop during a solve, with the native module each one needs.
COOPERATIVE = {
    "CoreTrail": ("hermax.incremental", "hermax.core.coretrail_native"),
    "UWrMaxSAT": ("hermax.incremental", "hermax.core.urmaxsat_py"),
    "UWrMaxSATCompetition": ("hermax.incremental", "hermax.core.urmaxsat_comp_py"),
    "UWrMaxSATComp": ("hermax.non_incremental", "hermax.core.urmaxsat_comp_py"),
    "CASHWMaxSAT": ("hermax.non_incremental", "hermax.core.cashwmaxsat"),
    "RC2": ("hermax.non_incremental", "pysat"),
    "CGSS": ("hermax.non_incremental", "pysat"),
}
VARS = 90


def _solver(name):
    module, native = COOPERATIVE[name]
    pytest.importorskip(native)
    return getattr(importlib.import_module(module), name)()


def _load_hard_instance(solver) -> None:
    """Weighted random Max-3-SAT, far slower to solve than any delay used here."""
    rng = random.Random(7)
    for _ in range(VARS):
        solver.new_var()
    for _ in range(900):
        clause = [v if rng.random() < 0.5 else -v for v in rng.sample(range(1, VARS + 1), 3)]
        solver.add_soft_relaxed(clause, rng.randint(1, 9), solver.new_var())


def _probe(name: str, scenario: str) -> None:
    solver = _solver(name)
    if scenario == "after-close":
        # Solvers must not leave a signal handler of their own behind.
        solver.add_clause([1, 2])
        solver.set_soft(-1, 1)
        solver.solve()
        solver.close()
        del solver
        print("READY", flush=True)
        try:
            time.sleep(30)
        except KeyboardInterrupt:
            print("RAISED", flush=True)
        return

    _load_hard_instance(solver)
    print("READY", flush=True)
    if scenario == "thread":
        # Ctrl-C reaches the main thread and also stops solves in others.
        finished = threading.Event()
        worker = threading.Thread(target=lambda: (solver.solve(), finished.set()))
        try:
            worker.start()
            finished.wait()
        except KeyboardInterrupt:
            print("RAISED", flush=True)
        # Not worker.join(): CPython may take an interrupted join for the end
        # of the thread.
        assert finished.wait(timeout=10)
        print(solver.get_status().name, flush=True)
        return

    try:
        solver.solve()
    except KeyboardInterrupt:
        print("RAISED", flush=True)
    status = solver.get_status()
    print(status.name, flush=True)
    if is_feasible(status):
        assert len(solver.get_model()) == solver.num_vars
        assert solver.get_cost() >= 0
    # The formula is intact: with its variables fixed, the optimum is the
    # weight of the clauses that assignment falsifies.
    for var in range(1, VARS + 1):
        solver.add_clause([var])
    rng = random.Random(7)
    expected = 0
    for _ in range(900):
        clause = [v if rng.random() < 0.5 else -v for v in rng.sample(range(1, VARS + 1), 3)]
        weight = rng.randint(1, 9)
        expected += weight * all(lit < 0 for lit in clause)
    assert solver.solve()
    assert solver.get_status() == SolveStatus.OPTIMUM
    assert solver.get_cost() == expected
    print("REUSED", flush=True)


def _interrupt(name: str, scenario: str) -> tuple[list[str], float]:
    child = subprocess.Popen(
        probe_command(_probe, name, scenario),
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = child.stdout.readline().strip()
        assert ready == "READY", child.communicate(timeout=10)[1]
        time.sleep(0.4)
        start = time.monotonic()
        os.kill(child.pid, signal.SIGINT)
        first = child.stdout.readline().strip()
        elapsed = time.monotonic() - start
        # communicate() would lose lines that readline() has buffered.
        stdout = child.stdout.read()
        stderr = child.stderr.read()
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert child.returncode == 0, stderr
    return [first, *stdout.split()], elapsed


@pytest.mark.parametrize("name", COOPERATIVE)
def test_ctrl_c_during_solve_raises_and_keeps_the_solver(name):
    _solver(name).close()
    lines, elapsed = _interrupt(name, "main")
    assert lines[0] == "RAISED"
    assert lines[1] in {"INTERRUPTED", "INTERRUPTED_SAT"}
    assert lines[2] == "REUSED"
    assert elapsed < 5


@pytest.mark.parametrize("name", ["CoreTrail"])
def test_ctrl_c_stops_a_solve_in_another_thread(name):
    _solver(name).close()
    lines, elapsed = _interrupt(name, "thread")
    assert lines[0] == "RAISED"
    assert lines[1] in {"INTERRUPTED", "INTERRUPTED_SAT"}
    assert elapsed < 5


@pytest.mark.parametrize("name", COOPERATIVE)
def test_ctrl_c_after_a_solver_was_closed_reaches_python(name):
    _solver(name).close()
    assert _interrupt(name, "after-close")[0] == ["RAISED"]


@pytest.mark.parametrize("name", ["CoreTrail", "UWrMaxSAT", "UWrMaxSATCompetition", "CASHWMaxSAT"])
def test_a_handler_that_does_not_raise_gets_the_interrupted_status(name):
    solver = _solver(name)
    _load_hard_instance(solver)
    delivered = []

    def handler(signum, frame):
        delivered.append(signum)

    original = signal.signal(signal.SIGINT, handler)
    # The solver may hold the GIL, so another process sends the signal.
    sender = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import os, time; time.sleep(0.5); os.kill({os.getpid()}, {int(signal.SIGINT)})",
        ]
    )
    try:
        feasible = solver.solve()
        assert sender.wait(timeout=10) == 0
        assert delivered == [signal.SIGINT]
        assert solver.get_status() in {SolveStatus.INTERRUPTED, SolveStatus.INTERRUPTED_SAT}
        assert feasible is (solver.get_status() == SolveStatus.INTERRUPTED_SAT)
        assert signal.getsignal(signal.SIGINT) is handler
    finally:
        signal.signal(signal.SIGINT, original)
        sender.kill()
        sender.wait()
        solver.close()


class _EndlessReplaySolver(OneShotSubprocessReplaySolverBase):
    worker_solver_class_path = "tests.time_limit_worker_solvers.IgnoreSigintSolver"
    default_signature = "endless"
    timeout_error_prefix = "endless"


def _isolated_probe() -> None:
    from hermax.internal import subprocess_oneshot

    popen = subprocess_oneshot.subprocess.Popen

    def recording_popen(*args, **kwargs):
        worker = popen(*args, **kwargs)
        print("READY", flush=True)
        print(worker.pid, flush=True)
        return worker

    subprocess_oneshot.subprocess.Popen = recording_popen
    solver = _EndlessReplaySolver()
    solver.add_clause([1])
    try:
        solver.solve()
    except KeyboardInterrupt:
        print("RAISED", solver.get_status().name, flush=True)


def test_ctrl_c_kills_the_worker_of_an_isolated_solver():
    child = subprocess.Popen(
        probe_command(_isolated_probe),
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "READY"
        worker_pid = int(child.stdout.readline())
        time.sleep(0.5)
        os.kill(child.pid, signal.SIGINT)
        stdout, _ = child.communicate(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert stdout.split() == ["RAISED", "INTERRUPTED"]
    with pytest.raises(ProcessLookupError):
        os.kill(worker_pid, 0)

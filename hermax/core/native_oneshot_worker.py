"""Private native one-shot workers behind the subprocess replay adapters.

The parent owns the public IPAMIR state; the worker creates a fresh native
formula from its journal. In particular, a replaceable unit preference is
never sent as multiple weighted clauses to an append-only native API.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib
import os
import signal
import threading
import time

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.internal.model_check import model_satisfies_hard_clauses


@contextmanager
def _call_on_interrupt(callback):
    """Call ``callback`` from another thread when the parent sends SIGINT.

    Python runs signal handlers only once the native search returns, but it
    writes to the wakeup descriptor at once.
    """
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    previous = signal.set_wakeup_fd(writer, warn_on_full_buffer=False)
    threading.Thread(target=lambda: os.read(reader, 1) and callback(), daemon=True).start()
    try:
        yield
    finally:
        signal.set_wakeup_fd(previous)
        os.close(writer)


class NativeOneShotWorker(ReplayFormulaSolverBase):
    native_module: str
    native_class: str
    native_signature: str
    # Whether the search ends with exit() and solve() takes a hook for it.
    exits: bool = True
    _exit_callback = None

    def _set_exit_callback(self, callback) -> None:
        self._exit_callback = callback

    def _adopt_journal(self, journal) -> None:
        """Use the formula from the parent as it is, instead of copying it."""
        self._journal = journal

    def signature(self) -> str:
        return self.native_signature

    def _run_replay_solve(self, assumptions):
        count = max(self._num_vars, max(map(abs, assumptions), default=0))
        if count == 0:
            # Empty formulas have a valid empty model, not an absent model.
            if any(not clause for clause in self._hard_clauses):
                return ReplaySolveResult(SolveStatus.UNSAT, None, None)
            return ReplaySolveResult(SolveStatus.OPTIMUM, [], 0)

        constructor = getattr(importlib.import_module(self.native_module), self.native_class)
        native = constructor()
        count = self._load_native(native, assumptions)

        def read_model():
            model = native.getModel(count)
            valid = model_satisfies_hard_clauses(self._hard_clauses, model)
            return model if valid and set(assumptions).issubset(model) else None

        if not self._solve_native(native, read_model):
            return ReplaySolveResult(SolveStatus.UNSAT, None, None)
        model = read_model()
        if model is None:
            return ReplaySolveResult(SolveStatus.ERROR, None, None)
        # ReplayFormulaSolverBase evaluates the original journal, not an
        # upper bound recomputed by a separate native SAT search.
        return ReplaySolveResult(SolveStatus.OPTIMUM, model, None)

    def _solve_native(self, native, read_model) -> bool:
        if self._exit_callback is None:
            return native.solve()
        # These solvers print their progress. Nothing reads the worker's stdout.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
        # Only one result can be sent, and the process ends right after it.
        ending = threading.Lock()

        def report(model, unsat=False) -> None:
            cost = None if model is None else self._compute_wrapper_cost(model)
            self._exit_callback(model, cost, unsat)

        def on_exit() -> None:
            ending.acquire()
            # Open-WBO-Inc exits with an encoding error on unsatisfiable
            # formulas. It saves a model before it encodes anything else, and
            # its searches have no conflict budget.
            has_model = getattr(native, "hasModel", None)
            report(read_model(), unsat=has_model is not None and not has_model())

        def on_interrupt() -> None:
            ending.acquire()
            load_unfinished = getattr(native, "loadUnfinished", None)
            for _ in range(20):
                # The search may be replacing its model right now.
                if load_unfinished is not None:
                    load_unfinished()
                model = read_model()
                if model is not None:
                    report(model)
                    os._exit(int(SolveStatus.INTERRUPTED_SAT))
                time.sleep(0.01)
            os._exit(int(SolveStatus.INTERRUPTED))

        with _call_on_interrupt(on_interrupt):
            found = native.solve(on_exit) if self.exits else native.solve()
            ending.acquire()
        return found


class LoandraWorker(NativeOneShotWorker):
    native_module = "hermax.core.loandra"
    native_class = "Loandra"
    native_signature = "Loandra"
    exits = False


class OpenWBOIncWorker(NativeOneShotWorker):
    native_module = "hermax.core.openwbo_inc"
    native_class = "OpenWBOInc"
    native_signature = "Open-WBO-Inc"


class TTOpenWBOIncWorker(NativeOneShotWorker):
    native_module = "hermax.core.tt_openwbo_inc"
    native_class = "TTOpenWBOInc"
    native_signature = "TT-Open-WBO-Inc"


class NuWLSCIBRWorker(NativeOneShotWorker):
    native_module = "hermax.core.nuwls_c_ibr"
    native_class = "NuWLSCIBR"
    native_signature = "NuWLS-c-IBR"


class SPBMaxSATCFPSWorker(NativeOneShotWorker):
    native_module = "hermax.core.spb_maxsat_c_fps"
    native_class = "SPBMaxSATCFPS"
    native_signature = "SPB-MaxSAT-c-FPS"

"""PySAT execution helpers shared by live and replayed SAT paths."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator, Optional, Sequence

from hermax.core.time_limits import validate_time_limit

if TYPE_CHECKING:  # Worker processes start faster without PySAT.
    from pysat.solvers import Solver as PySATSolver


@contextmanager
def pysat_keyboard_interrupts() -> Iterator[None]:
    """Raise ``KeyboardInterrupt`` where PySAT reports Ctrl-C as its own error."""
    try:
        yield
    except Exception as exc:
        if "keyboard interrupt" in str(exc).lower():
            raise KeyboardInterrupt from exc
        raise


def solve_pysat_with_time_limit(
    solver: PySATSolver,
    *,
    assumptions: Sequence[int],
    time_limit: Optional[float],
) -> Optional[bool]:
    """Solve a PySAT instance and clear a deadline-induced interrupt."""
    limit = validate_time_limit(time_limit)
    if limit is None:
        with pysat_keyboard_interrupts():
            return solver.solve(assumptions=list(assumptions))

    # Backends without interruption (CaDiCaL, Lingeling) raise here, before the
    # search, instead of running past the limit and losing the answer.
    solver.clear_interrupt()
    finished = threading.Event()

    def interrupt_when_due() -> None:
        if not finished.is_set():
            solver.interrupt()

    timer = threading.Timer(limit, interrupt_when_due)
    timer.start()
    try:
        return solver.solve_limited(
            assumptions=list(assumptions),
            expect_interrupt=True,
        )
    finally:
        finished.set()
        timer.cancel()
        timer.join()
        solver.clear_interrupt()

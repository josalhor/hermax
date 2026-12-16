"""Private native one-shot workers behind the subprocess replay adapters.

The parent owns the public IPAMIR state; the worker creates a fresh native
formula from its journal. In particular, a replaceable unit preference is
never sent as multiple weighted clauses to an append-only native API.
"""

from __future__ import annotations

import importlib

from hermax.core.ipamir_replay_base import ReplayFormulaSolverBase, ReplaySolveResult
from hermax.core.ipamir_solver_interface import SolveStatus
from hermax.internal.model_check import model_satisfies_hard_clauses


class NativeOneShotWorker(ReplayFormulaSolverBase):
    native_module: str
    native_class: str
    native_signature: str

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
        self._journal.replay(
            new_var=lambda _: native.newVar(),
            add_hard=lambda clause: native.addClause(clause),
            set_soft=lambda lit, weight: native.addClause([lit], weight),
            add_soft_nonunit=lambda clause, weight: native.addClause(clause, weight),
        )
        for _ in range(self._num_vars, count):
            native.newVar()
        for lit in assumptions:
            native.addClause([lit])

        if not native.solve():
            return ReplaySolveResult(SolveStatus.UNSAT, None, None)
        model = [var if native.getValue(var) else -var for var in range(1, count + 1)]
        if not model_satisfies_hard_clauses(self._hard_clauses, model) or not set(
            assumptions
        ).issubset(model):
            return ReplaySolveResult(SolveStatus.ERROR, None, None)
        # ReplayFormulaSolverBase evaluates the original journal, not an
        # upper bound recomputed by a separate native SAT search.
        return ReplaySolveResult(SolveStatus.OPTIMUM, model, None)


class LoandraWorker(NativeOneShotWorker):
    native_module = "hermax.core.loandra"
    native_class = "Loandra"
    native_signature = "Loandra (OLL path)"


class OpenWBOIncWorker(NativeOneShotWorker):
    native_module = "hermax.core.openwbo_inc"
    native_class = "OpenWBOInc"
    native_signature = "Open-WBO-Inc"


class TTOpenWBOIncWorker(NativeOneShotWorker):
    native_module = "hermax.core.tt_openwbo_inc"
    native_class = "TTOpenWBOInc"
    native_signature = "TT-Open-WBO-Inc"

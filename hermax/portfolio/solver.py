from __future__ import annotations

import inspect
import importlib
import math
import os
import tempfile
import time
import warnings
from enum import Enum
from itertools import chain
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Type

from hermax.core.ipamir_solver_interface import IPAMIRSolver, SolveStatus, is_feasible
from hermax.core.time_limits import validate_time_limit
from hermax.core.formula_journal import FormulaJournal
from hermax.core.utils import extract_wcnf_data, normalize_wcnf_formula, merged_wcnf_soft_units
from hermax.internal.maxsat_cli_parse import parse_maxsat_cli_output
from hermax.internal.model_check import check_model, maxsat_cost_of_model
from hermax.internal.subprocess_oneshot import (
    _dumps_frame,
    _HEADER_STRUCT,
    _interrupt_process,
    _kill_process,
    _loads_frame_from_bytes,
    _worker_cmd,
    _popen_kwargs,
    is_usable_response_after_time_limit,
)


PortfolioPolicy = str


class CallbackAction(Enum):
    CONTINUE = "CONTINUE"
    STOP = "STOP"
    DROP_CURRENT = "DROP_CURRENT"


@dataclass(frozen=True)
class AdjustTimeLimit:
    new_time_limit_s: float
    mode: str = "relative"  # "relative" | "absolute"


@dataclass(frozen=True)
class PortfolioEvent:
    event_type: str  # "HEARTBEAT" | "INCUMBENT"
    elapsed_s: float
    worker_id: Optional[int] = None
    cost: Optional[int | float] = None
    model: Optional[List[int]] = None
    is_optimal: bool = False


_INCOMPLETE_CLASS_PATH_MAP: Dict[str, str] = {
    "hermax.core.tt_openwbo_inc_py.tt_openwbo_inc_solver.TTOpenWBOIncSolver": "hermax.core.native_oneshot_worker.TTOpenWBOIncWorker",
    "hermax.core.openwbo_inc_py.openwbo_inc_solver.OpenWBOIncSolver": "hermax.core.native_oneshot_worker.OpenWBOIncWorker",
    "hermax.core.loandra_py.loandra_solver.LoandraSolver": "hermax.core.native_oneshot_worker.LoandraWorker",
    "hermax.non_incremental.incomplete.SPBMaxSATCFPS": "hermax.core.spb_maxsat_c_fps_py.spb_maxsat_c_fps_solver.SPBMaxSATCFPSSolver",
    "hermax.non_incremental.incomplete.NuWLSCIBR": "hermax.core.nuwls_c_ibr_py.nuwls_c_ibr_solver.NuWLSCIBRSolver",
    "hermax.non_incremental.incomplete.Loandra": "hermax.core.native_oneshot_worker.LoandraWorker",
    "hermax.non_incremental.incomplete.OpenWBOInc": "hermax.core.native_oneshot_worker.OpenWBOIncWorker",
    "hermax.non_incremental.incomplete.TTOpenWBOInc": "hermax.core.native_oneshot_worker.TTOpenWBOIncWorker",
    "hermax.core.spb_maxsat_c_fps_py.spb_maxsat_c_fps_subprocess.SPBMaxSATCFPS": "hermax.core.spb_maxsat_c_fps_py.spb_maxsat_c_fps_solver.SPBMaxSATCFPSSolver",
    "hermax.core.nuwls_c_ibr_py.nuwls_c_ibr_subprocess.NuWLSCIBR": "hermax.core.nuwls_c_ibr_py.nuwls_c_ibr_solver.NuWLSCIBRSolver",
    "hermax.core.loandra_py.loandra_subprocess.Loandra": "hermax.core.native_oneshot_worker.LoandraWorker",
    "hermax.core.openwbo_inc_py.openwbo_inc_subprocess.OpenWBOInc": "hermax.core.native_oneshot_worker.OpenWBOIncWorker",
    "hermax.core.tt_openwbo_inc_py.tt_openwbo_inc_subprocess.TTOpenWBOInc": "hermax.core.native_oneshot_worker.TTOpenWBOIncWorker",
}

_INCOMPLETE_WORKER_CLASSES: set[str] = set(_INCOMPLETE_CLASS_PATH_MAP.values())


def _class_path(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _worker_solver_path_for_class(cls: type) -> str:
    p = _class_path(cls)
    return _INCOMPLETE_CLASS_PATH_MAP.get(p, p)


def _effective_solver_key(cls: type) -> str:
    return _worker_solver_path_for_class(cls)


def _solver_is_available(cls: type) -> bool:
    try:
        if hasattr(cls, "is_available"):
            return bool(cls.is_available())
        return True
    except Exception:
        return False


def _solver_is_known_incomplete(worker_class_path: str) -> bool:
    return worker_class_path in _INCOMPLETE_WORKER_CLASSES


def _solver_proves_optimum(worker_class_path: str) -> bool:
    return not _solver_is_known_incomplete(worker_class_path)


def _solver_proves_unsat(worker_class_path: str) -> bool:
    return not _solver_is_known_incomplete(worker_class_path)


def _is_ipamir_solver_class(obj: Any) -> bool:
    try:
        return inspect.isclass(obj) and issubclass(obj, IPAMIRSolver) and obj is not IPAMIRSolver
    except Exception:
        return False


def _public_namespace_solver_classes(module_name: str) -> list[type]:
    mod = importlib.import_module(module_name)
    names = list(getattr(mod, "__all__", []))
    if not names:
        names = [n for n in dir(mod) if not n.startswith("_")]
    out: list[type] = []
    for name in names:
        obj = getattr(mod, name, None)
        if not _is_ipamir_solver_class(obj):
            continue
        try:
            if inspect.isabstract(obj):
                continue
        except Exception:
            pass
        out.append(obj)
    return out


def _discover_solver_classes_from_namespaces(
    namespace_modules: Sequence[str],
    *,
    include: Sequence[type] | None = None,
    exclude: Sequence[type] | None = None,
) -> list[type]:
    include_set = set(include or [])
    exclude_keys = {_effective_solver_key(c) for c in (exclude or []) if inspect.isclass(c)}
    seen: set[str] = set()
    classes: list[type] = []

    for module_name in namespace_modules:
        for cls in _public_namespace_solver_classes(module_name):
            key = _effective_solver_key(cls)
            if key in exclude_keys or key in seen:
                continue
            seen.add(key)
            classes.append(cls)

    for cls in include_set:
        if not _is_ipamir_solver_class(cls):
            continue
        key = _effective_solver_key(cls)
        if key in exclude_keys or key in seen:
            continue
        seen.add(key)
        classes.append(cls)

    classes.sort(key=lambda c: _effective_solver_key(c))
    return classes


@dataclass
class _WorkerProc:
    solver_name: str
    worker_class_path: str
    proc: Any
    stdout_file: Any
    stderr_file: Any
    start_s: float
    deadline_s: float
    timeout_s: float
    grace_s: float
    request_assumptions: List[int]
    done: bool = False
    timed_out: bool = False
    interrupted: bool = False
    killed: bool = False
    exit_code: Optional[int] = None
    stdout_raw: bytes = b""
    stderr_raw: bytes = b""
    response: Optional[Dict[str, Any]] = None
    protocol_error: Optional[str] = None
    elapsed_s: float = 0.0
    incumbent_path: Optional[str] = None
    incumbent_offset: int = 0

    def cleanup(self) -> None:
        try:
            self.stdout_file.close()
        except Exception:
            pass
        if self.incumbent_path is not None:
            try:
                os.unlink(self.incumbent_path)
            except FileNotFoundError:
                pass
        try:
            self.stderr_file.close()
        except Exception:
            pass


class PortfolioSolver(IPAMIRSolver):
    """
    Portfolio MaxSAT solver that races multiple Hermax solver classes in parallel.

    The portfolio is fake-incremental: it caches the formula in Python and
    replays an IPAMIR-level operation log into a fresh worker process per solver
    on each ``solve()`` call.
    """

    SUPPORTED_POLICIES = {
        "best_valid_until_time_limit",
        "first_valid",
        "first_optimal_or_best_until_time_limit",
    }
    _LEGACY_POLICY_NAMES = {
        "best_valid_until_timeout": "best_valid_until_time_limit",
        "first_optimal_or_best_until_timeout": "first_optimal_or_best_until_time_limit",
    }
    CALLBACK_HEARTBEAT_S = 1.0

    @property
    def supports_float_weights(self) -> bool:
        """Whether every configured worker supports native float costs."""
        return all(getattr(cls, "supports_float_weights", False) for cls in self._solver_classes)

    def __init__(
        self,
        solver_classes: Sequence[Type[IPAMIRSolver]],
        formula=None,
        *,
        per_solver_time_limit_s: float = 20.0,
        overall_time_limit_s: float = 0.0,
        time_limit_grace_s: float = 1.0,
        per_solver_timeout_s: Optional[float] = None,
        overall_timeout_s: Optional[float] = None,
        timeout_grace_s: Optional[float] = None,
        max_workers: int = 0,
        selection_policy: PortfolioPolicy = "first_optimal_or_best_until_time_limit",
        validate_model: bool = True,
        recompute_cost_from_model: bool = True,
        invalid_result_policy: str = "warn_drop",
        verbose_invalid: bool = True,
    ):
        formula = normalize_wcnf_formula(formula)
        super().__init__(formula)
        if not solver_classes:
            raise ValueError("solver_classes must be a non-empty sequence of solver classes.")
        if any(not inspect.isclass(worker) for worker in solver_classes):
            raise TypeError("solver_classes must contain solver classes.")
        if selection_policy in self._LEGACY_POLICY_NAMES:
            warnings.warn(
                f"{selection_policy!r} is deprecated; use "
                f"{self._LEGACY_POLICY_NAMES[selection_policy]!r}.",
                DeprecationWarning,
                stacklevel=2,
            )
            selection_policy = self._LEGACY_POLICY_NAMES[selection_policy]
        if selection_policy not in self.SUPPORTED_POLICIES:
            raise ValueError(f"Unsupported selection_policy={selection_policy!r}")
        if invalid_result_policy not in {"warn_drop", "drop", "ignore", "raise"}:
            raise ValueError(f"Unsupported invalid_result_policy={invalid_result_policy!r}")

        if per_solver_timeout_s is not None:
            warnings.warn(
                "per_solver_timeout_s is deprecated; use per_solver_time_limit_s.",
                DeprecationWarning,
                stacklevel=2,
            )
            per_solver_time_limit_s = per_solver_timeout_s
        if overall_timeout_s is not None:
            warnings.warn(
                "overall_timeout_s is deprecated; use overall_time_limit_s.",
                DeprecationWarning,
                stacklevel=2,
            )
            overall_time_limit_s = overall_timeout_s
        if timeout_grace_s is not None:
            warnings.warn(
                "timeout_grace_s is deprecated; use time_limit_grace_s.",
                DeprecationWarning,
                stacklevel=2,
            )
            time_limit_grace_s = timeout_grace_s

        self._solver_classes: list[type] = [cls for cls in solver_classes]
        self._per_solver_time_limit_s = float(per_solver_time_limit_s)
        self._overall_time_limit_s = float(overall_time_limit_s)
        self._time_limit_grace_s = float(time_limit_grace_s)
        self._max_workers = int(max_workers)
        if self._max_workers < 0:
            raise ValueError("max_workers must be >= 0")
        self._selection_policy = selection_policy
        self._validate_model = bool(validate_model)
        self._recompute_cost = bool(recompute_cost_from_model)
        self._invalid_result_policy = invalid_result_policy
        self._verbose_invalid = bool(verbose_invalid)

        self._closed = False
        self._journal = FormulaJournal()

        self._status = SolveStatus.UNKNOWN
        self._model: Optional[List[int]] = None
        self._last_cost: Optional[int | float] = None
        self._last_error: Optional[str] = None
        self._last_solver_name: Optional[str] = None
        self._last_run_details: list[dict[str, Any]] = []
        self._callback: Optional[Callable[..., Any]] = None
        self._callback_accepts_event: bool = True

        if formula is not None:
            self._load_initial_formula(formula)

    @property
    def _num_vars(self):
        return self._journal.num_vars

    @_num_vars.setter
    def _num_vars(self, value):
        self._journal.num_vars = value

    @property
    def _hard_clauses(self):
        return self._journal.hard_clauses

    @property
    def _softs(self):
        return [([lit], weight) for lit, weight in self._journal.soft_units.items()]

    @property
    def _ops(self):
        return self._ops_for_worker_replay()

    @classmethod
    def is_available(cls) -> bool:
        return True

    @classmethod
    def complete(cls, *args, **kwargs):
        return CompletePortfolioSolver(*args, **kwargs)

    @classmethod
    def incomplete(cls, *args, **kwargs):
        return IncompletePortfolioSolver(*args, **kwargs)

    @classmethod
    def performance(cls, *args, **kwargs):
        return PerformancePortfolioSolver(*args, **kwargs)

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("Solver is closed")

    def set_callback(self, callback: Optional[Callable[..., Any]]) -> None:
        """Register portfolio callback.

        Compatible signatures:
        * ``callback()`` (legacy - deprecated)
        * ``callback(event: PortfolioEvent)`` (preferred)
        """
        self._require_open()
        if callback is None:
            self._callback = None
            self._callback_accepts_event = True
            return
        if not callable(callback):
            raise TypeError("callback must be callable or None")
        accepts_event = True
        try:
            sig = inspect.signature(callback)
            required_positional = [
                p
                for p in sig.parameters.values()
                if p.kind
                in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                and p.default is inspect._empty
            ]
            if len(required_positional) == 0:
                accepts_event = False
            elif len(required_positional) >= 1:
                accepts_event = True
        except Exception:
            accepts_event = True
        self._callback = callback
        self._callback_accepts_event = bool(accepts_event)

    def _invalidate(self) -> None:
        self._status = SolveStatus.UNKNOWN
        self._model = None
        self._last_cost = None
        self._last_error = None
        self._last_solver_name = None
        self._last_run_details = []

    def new_var(self) -> int:
        self._require_open()
        self._num_vars += 1
        self._invalidate()
        return self._num_vars

    def add_clause(self, clause: list[int]) -> None:
        self._require_open()
        if not isinstance(clause, list):
            raise ValueError("Clause must be a list.")
        if any(isinstance(lit, bool) or not isinstance(lit, int) for lit in clause):
            raise TypeError("Clause literals must be integers.")
        if any(lit == 0 for lit in clause):
            raise ValueError("Clause literals cannot be 0.")
        cl = list(clause)
        for lit in cl:
            while abs(lit) > self._num_vars:
                self.new_var()
        self._journal.add_hard(cl)
        self._invalidate()

    def set_soft(self, lit: int, weight: int | float) -> None:
        self._require_open()
        if isinstance(lit, bool) or not isinstance(lit, int):
            raise TypeError("Soft literal must be an integer.")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise TypeError("Weight must be numeric.")
        self._validate_weight_capability(weight)
        lit = int(lit)
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if lit == 0:
            raise ValueError("Soft literal must be non-zero.")
        if weight < 0:
            raise ValueError("Weight must be non-negative.")
        while abs(lit) > self._num_vars:
            self.new_var()
        self._journal.set_soft(lit, weight)
        self._invalidate()

    def add_soft_unit(self, lit: int, weight: int | float) -> None:
        self._require_open()
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise TypeError("Weight must be numeric.")
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("Weight must be finite.")
        if weight <= 0:
            raise ValueError("Weight must be positive.")
        self.set_soft(lit, weight)

    def add_soft_relaxed(self, clause: list[int], weight: int | float, relax_var: int | None):
        self._require_open()
        # Mirror IPAMIRSolver while tracking exact replay op.
        if not isinstance(clause, list) or len(clause) == 0:
            raise ValueError("clause must be a non-empty list")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise TypeError("weight must be numeric")
        self._validate_weight_capability(weight)
        if isinstance(weight, float) and not math.isfinite(weight):
            raise ValueError("weight must be finite")
        if weight <= 0:
            raise ValueError("weight must be positive")
        if any(isinstance(lit, bool) or not isinstance(lit, int) for lit in clause):
            raise TypeError("Clause literals must be integers.")
        if any(lit == 0 for lit in clause):
            raise ValueError("Clause literals cannot be 0.")
        if relax_var is not None and (
            isinstance(relax_var, bool) or not isinstance(relax_var, int) or relax_var == 0
        ):
            raise ValueError("relax_var must be a non-zero integer literal")
        cl = list(clause)
        for lit in cl:
            while abs(lit) > self._num_vars:
                self.new_var()

        if relax_var is None:
            if len(cl) != 1:
                raise ValueError("relax_var=None only allowed for unit clauses")
            self.add_soft_unit(cl[0], weight)
            return None

        b = abs(relax_var)
        while b > self._num_vars:
            self.new_var()
        self._journal.add_hard([*cl, b])
        self._journal.set_soft(-b, weight)
        self._invalidate()
        return b

    def _validate_weight_capability(self, weight: int | float) -> None:
        if isinstance(weight, float) and not self.supports_float_weights:
            raise TypeError("All configured portfolio workers must support floating-point weights.")

    def _launch_workers(self, assumptions: list[int]) -> list[_WorkerProc]:
        workers: list[_WorkerProc] = []
        now = time.monotonic()
        for cls in self._solver_classes:
            w = self._spawn_worker(cls, assumptions, now)
            if w is not None:
                workers.append(w)
        return workers

    def _ops_for_worker_replay(self) -> list[tuple]:
        """Serialize canonical state, including final relaxation-literal weights.

        Replaying operation history can reorder overlapping set_soft and
        add_soft_relaxed updates. The journal is the single source of truth.
        Zero-weight removals are already absent, so workers need no special
        support for resetting a previously installed weight to zero.
        """
        out = [("new_var",) for _ in range(self._num_vars)]
        out.extend(("add_clause", list(clause)) for clause in self._hard_clauses)
        out.extend(("set_soft", lit, weight) for lit, weight in self._journal.soft_units.items())
        return out

    def _spawn_worker(
        self, cls: type, assumptions: list[int], now: Optional[float] = None
    ) -> Optional[_WorkerProc]:
        if now is None:
            now = time.monotonic()
        if not _solver_is_available(cls):
            self._last_run_details.append(
                {"solver": _class_path(cls), "status": "SKIP", "reason": "unavailable"}
            )
            return None
        worker_class_path = _worker_solver_path_for_class(cls)
        with tempfile.NamedTemporaryFile(
            prefix="hermax-incumbent-", delete=False
        ) as incumbent_file:
            incumbent_path = incumbent_file.name
        req = {
            "solver_class_path": worker_class_path,
            "snapshot": self._journal.snapshot(),
            "assumptions": [int(a) for a in assumptions],
            "incumbent_path": incumbent_path,
        }
        req_bytes = _dumps_frame(req)
        stdout_f = stderr_f = proc = None
        try:
            stdout_f = tempfile.TemporaryFile()
            stderr_f = tempfile.TemporaryFile()
            kwargs = _popen_kwargs()
            kwargs["stdout"] = stdout_f
            kwargs["stderr"] = stderr_f
            proc = __import__("subprocess").Popen(_worker_cmd(), **kwargs)
            assert proc.stdin is not None
            proc.stdin.write(req_bytes)
            proc.stdin.flush()
            proc.stdin.close()
        except BaseException:
            if proc is not None and proc.poll() is None:
                _kill_process(proc)
                proc.wait()
            if stdout_f is not None:
                stdout_f.close()
            if stderr_f is not None:
                stderr_f.close()
            os.unlink(incumbent_path)
            raise
        return _WorkerProc(
            solver_name=cls.__name__,
            worker_class_path=worker_class_path,
            incumbent_path=incumbent_path,
            proc=proc,
            stdout_file=stdout_f,
            stderr_file=stderr_f,
            start_s=now,
            deadline_s=now + self._per_solver_time_limit_s,
            timeout_s=self._per_solver_time_limit_s,
            grace_s=self._time_limit_grace_s,
            request_assumptions=list(assumptions),
        )

    def _spawn_next_available_worker(
        self,
        pending_classes: list[type],
        assumptions: list[int],
        now: Optional[float] = None,
    ) -> Optional[_WorkerProc]:
        """Start the next available solver, skipping unavailable candidates."""
        while pending_classes:
            worker = self._spawn_worker(pending_classes.pop(0), assumptions, now)
            if worker is not None:
                return worker
        return None

    def _finalize_worker(self, w: _WorkerProc) -> None:
        if w.done:
            return
        code = w.proc.poll()
        if code is None:
            return
        w.exit_code = int(code)
        w.elapsed_s = time.monotonic() - w.start_s
        try:
            w.stdout_file.seek(0)
            w.stdout_raw = w.stdout_file.read() or b""
        except Exception:
            w.stdout_raw = b""
        try:
            w.stderr_file.seek(0)
            w.stderr_raw = w.stderr_file.read() or b""
        except Exception:
            w.stderr_raw = b""
        if w.stderr_raw:
            try:
                resp = _loads_frame_from_bytes(w.stderr_raw)
                if isinstance(resp, dict):
                    w.response = resp
            except Exception as e:
                w.protocol_error = f"{type(e).__name__}: {e}"
        w.done = True

    def _timeout_worker(self, w: _WorkerProc) -> None:
        if w.done:
            return
        if w.proc.poll() is not None:
            self._finalize_worker(w)
            return
        w.timed_out = True
        w.interrupted = _interrupt_process(w.proc)
        deadline = time.monotonic() + max(0.0, w.grace_s)
        while time.monotonic() < deadline:
            if w.proc.poll() is not None:
                break
            time.sleep(0.01)
        if w.proc.poll() is None:
            w.killed = _kill_process(w.proc)
        try:
            w.proc.wait(timeout=max(0.0, w.grace_s))
        except Exception:
            pass
        self._finalize_worker(w)

    def _validate_candidate(
        self,
        w: _WorkerProc,
        status: SolveStatus,
        model: Optional[list[int]],
        cost: Optional[int | float],
    ) -> tuple[bool, Optional[int | float], Optional[str]]:
        if not is_feasible(status):
            return True, cost, None
        if model is None:
            return False, None, "feasible status without model"
        if self._validate_model and any(lit == 0 or abs(lit) > self._num_vars for lit in model):
            return False, None, "model contains literals outside the declared variable range"
        assumptions_hard = [[int(a)] for a in w.request_assumptions]
        chk = check_model(
            model, chain(self._hard_clauses, assumptions_hard), self._softs, reported_cost=cost
        )
        if self._validate_model and not chk.hards_ok:
            return False, None, "model violates hard clauses"
        final_cost = cost
        if self._recompute_cost:
            final_cost = chk.recomputed_cost
        elif cost is None:
            final_cost = chk.recomputed_cost
        if (
            (not self._recompute_cost)
            and (cost is not None)
            and self._validate_model
            and chk.reported_cost_matches is False
        ):
            return False, None, f"reported cost {cost} != recomputed {chk.recomputed_cost}"
        return True, final_cost, None

    def _read_incumbents(self, w: _WorkerProc) -> list[dict[str, Any]]:
        """Read complete incumbent reports; leave partial frames for the next poll."""
        if w.incumbent_path is None:
            return []
        candidates = []
        with open(w.incumbent_path, "rb") as stream:
            stream.seek(w.incumbent_offset)
            while True:
                header = stream.read(_HEADER_STRUCT.size)
                if len(header) != _HEADER_STRUCT.size:
                    break
                (size,) = _HEADER_STRUCT.unpack(header)
                payload = stream.read(size)
                if len(payload) != size:
                    break
                w.incumbent_offset = stream.tell()
                try:
                    report = _loads_frame_from_bytes(header + payload)
                    model = report["model"]
                    cost = report["cost"]
                    if (
                        not isinstance(model, list)
                        or isinstance(cost, bool)
                        or not isinstance(cost, (int, float))
                        or (isinstance(cost, float) and not math.isfinite(cost))
                    ):
                        raise ValueError("invalid incumbent model or cost")
                    actual_cost = maxsat_cost_of_model(model, self._softs)
                    rank = actual_cost if self._recompute_cost else cost
                    candidates.append((rank, model, cost))
                except (KeyError, TypeError, ValueError) as exc:
                    self._handle_invalid(w.solver_name, str(exc))
        # Only the best valid report in this batch can affect the result.
        for _, model, cost in sorted(candidates, key=lambda item: item[0]):
            valid, final_cost, reason = self._validate_candidate(
                w, SolveStatus.INTERRUPTED_SAT, model, cost
            )
            if valid:
                return [
                    {
                        "solver": w.solver_name,
                        "status": SolveStatus.INTERRUPTED_SAT,
                        "cost": final_cost,
                        "model": model,
                    }
                ]
            self._handle_invalid(w.solver_name, reason or "invalid incumbent")
        return []

    def _handle_invalid(self, solver_name: str, reason: str) -> None:
        if self._invalid_result_policy == "ignore":
            return
        msg = f"PortfolioSolver dropped invalid result from {solver_name}: {reason}"
        if self._invalid_result_policy == "raise":
            raise RuntimeError(msg)
        if self._invalid_result_policy in {"warn_drop", "drop"} and self._verbose_invalid:
            warnings.warn(msg, RuntimeWarning, stacklevel=2)

    def _apply_worker_result(self, w: _WorkerProc) -> Optional[dict[str, Any]]:
        detail: dict[str, Any] = {
            "solver": w.solver_name,
            "worker_class_path": w.worker_class_path,
            "elapsed_s": w.elapsed_s,
            "exit_code": w.exit_code,
            "timed_out": w.timed_out,
            "interrupted": w.interrupted,
            "killed": w.killed,
        }

        if w.timed_out and not is_usable_response_after_time_limit(w.response):
            detail["status"] = "TIMEOUT"
            if w.response is not None:
                detail["timeout_error_type"] = w.response.get("error_type")
                detail["timeout_error"] = w.response.get("error")
            self._last_run_details.append(detail)
            return None

        resp = w.response
        if resp is None and w.exit_code in {10, 20, 30, 40, 50}:
            st, obj, model = parse_maxsat_cli_output(
                (w.stdout_raw or b"").decode("utf-8", errors="replace"), num_vars=self._num_vars
            )
            if st is None:
                st = {
                    10: SolveStatus.INTERRUPTED_SAT,
                    20: SolveStatus.UNSAT,
                    30: SolveStatus.OPTIMUM,
                }.get(w.exit_code, SolveStatus.ERROR)
            status = st
            cost = obj
            model_list = None if model is None else [int(x) for x in model]
            ok, final_cost, invalid_reason = self._validate_candidate(w, status, model_list, cost)
            if not ok:
                self._handle_invalid(w.solver_name, invalid_reason or "invalid result")
                detail["status"] = "INVALID"
                detail["invalid_reason"] = invalid_reason
                self._last_run_details.append(detail)
                return None
            detail.update({"status": status.name, "cost": final_cost})
            self._last_run_details.append(detail)
            return {
                "solver": w.solver_name,
                "status": status,
                "cost": final_cost,
                "model": model_list,
            }

        if resp is None:
            detail["status"] = "ERR"
            if w.protocol_error:
                detail["protocol_error"] = w.protocol_error
            self._last_run_details.append(detail)
            return None

        if not resp.get("ok", False):
            detail["status"] = "ERR"
            detail["error"] = resp.get("error")
            detail["error_type"] = resp.get("error_type")
            self._last_run_details.append(detail)
            return None

        try:
            status = SolveStatus(int(resp["status"]))
        except Exception:
            detail["status"] = "ERR"
            detail["error"] = "invalid status"
            self._last_run_details.append(detail)
            return None

        model = resp.get("model")
        if model is not None and (
            not isinstance(model, list)
            or any(isinstance(literal, bool) or not isinstance(literal, int) for literal in model)
        ):
            detail["status"] = "INVALID"
            detail["invalid_reason"] = "model contains non-integer literals"
            self._last_run_details.append(detail)
            return None
        model_list = None if model is None else list(model)
        cost = None
        if resp.get("cost") is not None:
            raw_cost = resp["cost"]
            if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
                raise TypeError("worker cost must be numeric")
            if isinstance(raw_cost, float) and not math.isfinite(raw_cost):
                raise ValueError("worker cost must be finite")
            cost = raw_cost
        ok, final_cost, invalid_reason = self._validate_candidate(w, status, model_list, cost)
        if not ok:
            self._handle_invalid(w.solver_name, invalid_reason or "invalid result")
            detail["status"] = "INVALID"
            detail["invalid_reason"] = invalid_reason
            self._last_run_details.append(detail)
            return None

        detail.update({"status": status.name, "cost": final_cost})
        self._last_run_details.append(detail)
        return {"solver": w.solver_name, "status": status, "cost": final_cost, "model": model_list}

    def _is_strict_improvement(
        self,
        prev_best: Optional[dict[str, Any]],
        new_best: Optional[dict[str, Any]],
    ) -> bool:
        if new_best is None:
            return False
        if prev_best is None:
            return True
        if new_best is prev_best:
            return False
        prev_cost = prev_best.get("cost")
        new_cost = new_best.get("cost")
        if new_cost is None:
            return False
        if prev_cost is None:
            return True
        return new_cost < prev_cost

    def _invoke_callback(self, event: PortfolioEvent):
        cb = self._callback
        if cb is None:
            return None
        try:
            if self._callback_accepts_event:
                return cb(event)
            return cb()
        except Exception:
            # Callback failures are interpreted as STOP by design.
            return CallbackAction.STOP

    def _apply_callback_action(
        self,
        action,
        *,
        event: PortfolioEvent,
        now: float,
        t0: float,
        overall_deadline: Optional[float],
        active: set[int],
        workers: list[_WorkerProc],
    ) -> Optional[float]:
        if action is None or action == CallbackAction.CONTINUE:
            return overall_deadline

        if action == CallbackAction.STOP:
            for i in list(active):
                self._timeout_worker(workers[i])
                self._apply_worker_result(workers[i])
                active.discard(i)
            return overall_deadline

        if action == CallbackAction.DROP_CURRENT:
            wid = event.worker_id
            if wid is not None and int(wid) in active:
                self._timeout_worker(workers[int(wid)])
                self._apply_worker_result(workers[int(wid)])
                active.discard(int(wid))
            return overall_deadline

        if isinstance(action, AdjustTimeLimit):
            new_timeout = max(0.0, float(action.new_time_limit_s))
            mode = str(action.mode).lower()
            if mode == "absolute":
                new_deadline = t0 + new_timeout
            elif mode == "relative":
                new_deadline = now + new_timeout
            else:
                return overall_deadline
            overall_deadline = float(new_deadline)
            for i in list(active):
                workers[i].deadline_s = min(float(workers[i].deadline_s), float(overall_deadline))
            return overall_deadline

        return overall_deadline

    def solve(
        self,
        assumptions: Optional[List[int]] = None,
        raise_on_abnormal: bool = False,
        time_limit: Optional[float] = None,
    ) -> bool:
        self._require_open()
        limit = validate_time_limit(time_limit)
        if assumptions is not None and (
            not isinstance(assumptions, list)
            or any(isinstance(a, bool) or not isinstance(a, int) for a in assumptions)
        ):
            raise TypeError("Assumptions must be integers.")
        assumps = list(assumptions) if assumptions else []
        if any(lit == 0 for lit in assumps):
            raise ValueError("Assumptions must be non-zero integers.")
        self._invalidate()
        for lit in assumps:
            while abs(lit) > self._num_vars:
                self.new_var()

        t0 = time.monotonic()
        overall_timeout = self._overall_time_limit_s if limit is None else limit
        overall_deadline = None if overall_timeout <= 0 else (t0 + overall_timeout)
        max_parallel = self._max_workers if self._max_workers > 0 else len(self._solver_classes)
        pending_classes = list(self._solver_classes)
        workers: list[_WorkerProc] = []
        while pending_classes and len(workers) < max_parallel:
            w = self._spawn_next_available_worker(pending_classes, assumps)
            if w is not None:
                if overall_deadline is not None:
                    w.deadline_s = min(float(w.deadline_s), float(overall_deadline))
                workers.append(w)
        if not workers:
            self._status = SolveStatus.ERROR
            self._last_error = "No available solver workers"
            if raise_on_abnormal:
                raise RuntimeError(self._last_error)
            return False

        best: Optional[dict[str, Any]] = None
        saw_trusted_unsat = False
        saw_untrusted_unsat = False
        active = set(range(len(workers)))
        next_callback_s = t0 + float(self.CALLBACK_HEARTBEAT_S)
        pending_incumbent_event: Optional[PortfolioEvent] = None

        def collect_incumbents(worker: _WorkerProc, worker_id: int) -> None:
            nonlocal best, pending_incumbent_event
            for candidate in self._read_incumbents(worker):
                previous = best
                best = self._choose_best(best, candidate)
                if self._is_strict_improvement(previous, best):
                    pending_incumbent_event = PortfolioEvent(
                        event_type="INCUMBENT",
                        elapsed_s=max(0.0, time.monotonic() - t0),
                        worker_id=worker_id,
                        cost=best["cost"],
                        model=list(best["model"]),
                        is_optimal=False,
                    )

        try:
            while active:
                now = time.monotonic()
                for i in list(active):
                    collect_incumbents(workers[i], i)
                    if best is not None and self._selection_policy == "first_valid":
                        for j in list(active):
                            self._timeout_worker(workers[j])
                            active.discard(j)
                        break
                if not active:
                    break
                if overall_deadline is not None and now >= overall_deadline:
                    for i in list(active):
                        worker = workers[i]
                        self._timeout_worker(worker)
                        collect_incumbents(worker, i)
                        cand = self._apply_worker_result(worker)
                        if cand:
                            best = self._choose_best(best, cand)
                        active.discard(i)
                    break

                progressed = False
                for i in list(active):
                    w = workers[i]
                    if now >= w.deadline_s:
                        self._timeout_worker(w)
                        collect_incumbents(w, i)
                        cand = self._apply_worker_result(w)
                        if cand:
                            prev_best = best
                            best = self._choose_best(best, cand)
                            if self._is_strict_improvement(prev_best, best):
                                pending_incumbent_event = PortfolioEvent(
                                    event_type="INCUMBENT",
                                    elapsed_s=max(0.0, float(now - t0)),
                                    worker_id=int(i),
                                    cost=best.get("cost"),
                                    model=None
                                    if best.get("model") is None
                                    else list(best["model"]),
                                    is_optimal=(best.get("status") == SolveStatus.OPTIMUM),
                                )
                        active.discard(i)
                        progressed = True
                        continue
                    self._finalize_worker(w)
                    if w.done:
                        collect_incumbents(w, i)
                        cand = self._apply_worker_result(w)
                        if cand:
                            prev_best = best
                            best = self._choose_best(best, cand)
                            if self._is_strict_improvement(prev_best, best):
                                pending_incumbent_event = PortfolioEvent(
                                    event_type="INCUMBENT",
                                    elapsed_s=max(0.0, float(now - t0)),
                                    worker_id=int(i),
                                    cost=best.get("cost"),
                                    model=None
                                    if best.get("model") is None
                                    else list(best["model"]),
                                    is_optimal=(best.get("status") == SolveStatus.OPTIMUM),
                                )
                            st = cand["status"]
                            if st == SolveStatus.UNSAT:
                                if _solver_proves_unsat(w.worker_class_path):
                                    saw_trusted_unsat = True
                                else:
                                    saw_untrusted_unsat = True
                            if self._should_early_stop(cand, w.worker_class_path):
                                for j in list(active):
                                    if j != i:
                                        self._timeout_worker(workers[j])
                                        self._apply_worker_result(workers[j])
                                        active.discard(j)
                                active.discard(i)
                                progressed = True
                                break
                        else:
                            # trust UNSAT only if parsed/structured candidate was unavailable -> no.
                            pass
                        active.discard(i)
                        nw = self._spawn_next_available_worker(pending_classes, assumps)
                        if nw is not None:
                            if overall_deadline is not None:
                                nw.deadline_s = min(float(nw.deadline_s), float(overall_deadline))
                            workers.append(nw)
                            active.add(len(workers) - 1)
                        progressed = True

                now2 = time.monotonic()
                if self._callback is not None and now2 >= next_callback_s:
                    evt = pending_incumbent_event
                    if evt is None:
                        evt = PortfolioEvent(
                            event_type="HEARTBEAT",
                            elapsed_s=max(0.0, float(now2 - t0)),
                            worker_id=None,
                            cost=None,
                            model=None,
                            is_optimal=False,
                        )
                    pending_incumbent_event = None
                    action = self._invoke_callback(evt)
                    overall_deadline = self._apply_callback_action(
                        action,
                        event=evt,
                        now=now2,
                        t0=t0,
                        overall_deadline=overall_deadline,
                        active=active,
                        workers=workers,
                    )
                    next_callback_s = now2 + float(self.CALLBACK_HEARTBEAT_S)
                if not progressed:
                    time.sleep(0.01)
        finally:
            for w in workers:
                try:
                    if w.proc.poll() is None:
                        self._timeout_worker(w)
                    if not w.done:
                        self._finalize_worker(w)
                except Exception:
                    pass
                w.cleanup()

        if self._callback is not None and pending_incumbent_event is not None:
            _ = self._invoke_callback(pending_incumbent_event)

        if best is not None and is_feasible(best["status"]):
            self._model = list(best["model"]) if best.get("model") is not None else None
            self._last_cost = best.get("cost")
            self._last_solver_name = str(best["solver"])
            if best["status"] == SolveStatus.OPTIMUM:
                self._status = SolveStatus.OPTIMUM
            else:
                self._status = SolveStatus.INTERRUPTED_SAT
            return True

        if saw_trusted_unsat:
            self._status = SolveStatus.UNSAT
            return False

        # No valid result found.
        any_timeout = any(d.get("status") == "TIMEOUT" for d in self._last_run_details)
        if any_timeout:
            self._status = SolveStatus.INTERRUPTED
        elif saw_untrusted_unsat:
            self._status = SolveStatus.UNKNOWN
        else:
            self._status = SolveStatus.ERROR
        self._last_error = "No valid portfolio result"
        if raise_on_abnormal:
            raise RuntimeError(self._last_error)
        return False

    def _choose_best(self, cur: Optional[dict[str, Any]], cand: dict[str, Any]) -> dict[str, Any]:
        if cur is None:
            return cand
        cst = cand.get("status")
        rst = cur.get("status")
        # Prefer OPTIMUM over non-optimum if same/unknown cost.
        if cst == SolveStatus.OPTIMUM and rst != SolveStatus.OPTIMUM:
            if cand.get("cost") is not None and cur.get("cost") is not None:
                if cand["cost"] > cur["cost"]:
                    return cur
            return cand
        if cand.get("cost") is None:
            return cur
        if cur.get("cost") is None:
            return cand
        return cand if cand["cost"] < cur["cost"] else cur

    def _should_early_stop(self, cand: dict[str, Any], worker_class_path: str) -> bool:
        pol = self._selection_policy
        st: SolveStatus = cand["status"]
        if pol == "first_valid":
            return is_feasible(st)
        if pol == "best_valid_until_time_limit":
            return False
        if pol == "first_optimal_or_best_until_time_limit":
            return st == SolveStatus.OPTIMUM and _solver_proves_optimum(worker_class_path)
        return False

    def get_status(self) -> SolveStatus:
        return self._status

    def get_cost(self) -> int | float:
        if not is_feasible(self._status):
            raise RuntimeError("Cost is only available for feasible status.")
        if self._last_cost is None:
            raise RuntimeError("Objective value unavailable")
        return self._last_cost

    def val(self, lit: int) -> int:
        if not is_feasible(self._status) or self._model is None:
            raise RuntimeError("Model is not available.")
        lit = int(lit)
        if lit == 0:
            raise ValueError("Literal 0 is invalid.")
        v = abs(lit)
        if v > self._num_vars:
            raise ValueError("Invalid literal for val().")
        m = self._model[v - 1]
        return 1 if m == (v if lit > 0 else -v) else -1

    def get_model(self) -> Optional[List[int]]:
        if not is_feasible(self._status):
            raise RuntimeError("Model is only available for feasible status.")
        return list(self._model) if self._model is not None else None

    def signature(self) -> str:
        names = ", ".join(cls.__name__ for cls in self._solver_classes)
        return f"PortfolioSolver[{self._selection_policy}]({names})"

    def close(self) -> None:
        self._closed = True
        self._journal.clear()
        self._invalidate()

    def _load_initial_formula(self, formula) -> None:
        data = extract_wcnf_data(formula)
        max_hard = max((abs(int(lit)) for clause in data.hard for lit in clause), default=0)
        max_soft = max((abs(int(lit)) for clause, _ in data.soft for lit in clause), default=0)
        for _ in range(max(data.num_vars, max_hard, max_soft)):
            self.new_var()
        for cl in data.hard:
            self.add_clause(list(map(int, cl)))
        for cl, w in merged_wcnf_soft_units(data.soft):
            cl2 = list(map(int, cl))
            if len(cl2) == 1:
                self.add_soft_unit(cl2[0], w)
            else:
                b = self.new_var()
                self.add_soft_relaxed(cl2, w, relax_var=b)

    @property
    def last_run_details(self) -> list[dict[str, Any]]:
        return [dict(x) for x in self._last_run_details]


class _AutoPortfolioSolver(PortfolioSolver):
    _NAMESPACE_MODULES: tuple[str, ...] = ()

    def __init__(
        self,
        formula=None,
        *,
        include: Sequence[type] | None = None,
        exclude: Sequence[type] | None = None,
        **kwargs,
    ):
        classes = _discover_solver_classes_from_namespaces(
            self._NAMESPACE_MODULES,
            include=include,
            exclude=exclude,
        )
        if not classes:
            raise ValueError(f"No solver classes discovered for preset {type(self).__name__}")
        super().__init__(classes, formula=formula, **kwargs)

    @classmethod
    def discovered_solver_classes(
        cls,
        *,
        include: Sequence[type] | None = None,
        exclude: Sequence[type] | None = None,
    ) -> list[type]:
        return _discover_solver_classes_from_namespaces(
            cls._NAMESPACE_MODULES, include=include, exclude=exclude
        )


class CompletePortfolioSolver(_AutoPortfolioSolver):
    """Auto-discovered portfolio over incremental + non-incremental (complete/reentrant) namespaces."""

    _NAMESPACE_MODULES = ("hermax.incremental", "hermax.non_incremental")


class IncompletePortfolioSolver(_AutoPortfolioSolver):
    """Auto-discovered portfolio over incomplete subprocess-backed namespace."""

    _NAMESPACE_MODULES = ("hermax.non_incremental.incomplete",)


class PerformancePortfolioSolver(_AutoPortfolioSolver):
    """Auto-discovered mixed portfolio over complete + incomplete namespaces."""

    _NAMESPACE_MODULES = (
        "hermax.incremental",
        "hermax.non_incremental",
        "hermax.non_incremental.incomplete",
    )

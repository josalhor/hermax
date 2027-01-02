from __future__ import annotations

import pickle
import sys
import traceback
from typing import Any, Dict

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.internal.subprocess_oneshot import _HEADER_STRUCT, resolve_object


def _read_frame(stream) -> Any:
    header = stream.read(_HEADER_STRUCT.size)
    if len(header) != _HEADER_STRUCT.size:
        raise EOFError("Missing frame header")
    (nbytes,) = _HEADER_STRUCT.unpack(header)
    payload = stream.read(nbytes)
    if len(payload) != nbytes:
        raise EOFError("Truncated frame payload")
    return pickle.loads(payload)


def _write_frame(stream, obj: Any) -> None:
    payload = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(_HEADER_STRUCT.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def _load_formula(solver, journal) -> None:
    adopt_journal = getattr(solver, "_adopt_journal", None)
    if callable(adopt_journal):
        adopt_journal(journal)
        return
    try:
        for _ in range(journal.num_vars):
            solver.new_var()
    except NotImplementedError:
        pass  # Some wrappers size variables on demand only.
    solver.add_clauses(journal.hard_clauses)
    for lit, weight in journal.soft_units.items():
        solver.set_soft(lit, weight)
    for clause, weight in journal.soft_nonunit:
        solver.add_clause(list(clause), weight)


def _run_request(req: Dict[str, Any]) -> Dict[str, Any]:
    cls_path = req["solver_class_path"]
    assumptions = req["assumptions"]
    solver_cls = resolve_object(cls_path)
    solver = solver_cls()
    try:
        incumbent_path = req.get("incumbent_path")
        set_incumbent_callback = getattr(solver, "_set_incumbent_callback", None)
        if incumbent_path and callable(set_incumbent_callback):

            def report_incumbent(model, cost):
                with open(incumbent_path, "ab") as stream:
                    _write_frame(stream, {"model": model, "cost": cost})

            set_incumbent_callback(report_incumbent)
        set_exit_callback = getattr(solver, "_set_exit_callback", None)
        if callable(set_exit_callback):

            def report_exit(model, cost, unsat):
                # The parent adds the status, which only the exit code tells.
                _write_frame(
                    sys.stderr.buffer,
                    {
                        "ok": True,
                        "exited": True,
                        "signature": solver.signature(),
                        "model": model,
                        "cost": cost,
                        "unsat": unsat,
                    },
                )

            set_exit_callback(report_exit)
        # Nothing else may keep the formula: the solver is about to need the memory.
        _load_formula(solver, pickle.loads(req.pop("formula")))
        try:
            solver.solve(assumptions=assumptions, raise_on_abnormal=False)
        except KeyboardInterrupt:
            # The parent stops workers with SIGINT. Report what was found.
            if solver.get_status() not in (
                SolveStatus.INTERRUPTED_SAT,
                SolveStatus.UNSAT,
                SolveStatus.OPTIMUM,
            ):
                raise

        status = solver.get_status()
        response: Dict[str, Any] = {
            "ok": True,
            "is_sat": is_feasible(status),
            "status": int(status),
            "status_name": getattr(status, "name", str(status)),
            "signature": None,
            "cost": None,
            "model": None,
        }
        try:
            response["signature"] = solver.signature()
        except Exception:
            pass
        try:
            response["cost"] = solver.get_cost()
        except Exception:
            pass
        try:
            model = solver.get_model()
            response["model"] = list(model) if model is not None else None
        except Exception:
            pass
        return response
    finally:
        try:
            solver.close()
        except Exception:
            pass


def main() -> int:
    try:
        req = _read_frame(sys.stdin.buffer)
        resp = _run_request(req)
        _write_frame(sys.stderr.buffer, resp)
        return 0
    except BaseException as e:
        err = {
            "ok": False,
            "error_type": type(e).__name__,
            "error": str(e),
            "traceback": traceback.format_exc(),
        }
        try:
            _write_frame(sys.stderr.buffer, err)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

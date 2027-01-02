from __future__ import annotations

from pathlib import Path

import pytest
from pysat.formula import WCNF

from hermax.core.ipamir_solver_interface import SolveStatus, is_feasible
from hermax.incremental import UWrMaxSAT
from hermax.non_incremental import CGSS
from hermax.non_incremental.incomplete import Loandra, OpenWBOInc
from hermax.portfolio import (
    CompletePortfolioSolver,
    IncompletePortfolioSolver,
    PerformancePortfolioSolver,
    PortfolioSolver,
)
from hermax.portfolio.solver import _worker_solver_path_for_class
from hermax.portfolio._test_solvers import (
    BadModelCostSolver,
    ContradictoryModelSolver,
    NonIntegerModelSolver,
)


DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def test_portfolio_rejects_zero_relaxation_variable():
    p = PortfolioSolver([BadModelCostSolver], max_workers=1)
    with pytest.raises(ValueError, match="zero|non-zero|literal"):
        p.add_soft_relaxed([1, 2], 1, relax_var=0)


def _load_small_wcnf(name: str) -> WCNF:
    return WCNF(from_file=str(DATA_DIR / name))


def _pick_available_solver_classes():
    classes = [UWrMaxSAT]
    if CGSS.is_available():
        classes.append(CGSS)
    for cls in (Loandra, OpenWBOInc):
        if cls.is_available():
            classes.append(cls)
    return classes


def test_portfolio_mixed_classes_on_real_data_optimum():
    # Small instance from tests/data to keep runtime stable.
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    classes = _pick_available_solver_classes()
    p = PortfolioSolver(
        classes,
        formula=wcnf,
        per_solver_time_limit_s=5.0,
        overall_time_limit_s=8.0,
        selection_policy="first_optimal_or_best_until_time_limit",
    )
    ok = p.solve()
    assert ok is True
    assert is_feasible(p.get_status())
    # At least one complete backend should return an optimum on this small instance.
    assert p.get_status() in (SolveStatus.OPTIMUM, SolveStatus.INTERRUPTED_SAT)
    model = p.get_model()
    cost = p.get_cost()
    assert model is not None
    assert isinstance(cost, int)
    p.close()


def test_portfolio_accepts_python_classes_and_handles_invalid_solver_result():
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    p = PortfolioSolver(
        [BadModelCostSolver, UWrMaxSAT],
        formula=wcnf,
        per_solver_time_limit_s=5.0,
        overall_time_limit_s=8.0,
        selection_policy="first_optimal_or_best_until_time_limit",
        validate_model=True,
        recompute_cost_from_model=True,
        invalid_result_policy="warn_drop",
    )
    ok = p.solve()
    assert ok is True
    assert is_feasible(p.get_status())
    # The fake solver should be dropped, so the selected solver should not be the fake one.
    assert p._last_solver_name != "BadModelCostSolver"
    details = p.last_run_details
    assert any(
        d.get("solver") == "BadModelCostSolver" and d.get("status") == "INVALID" for d in details
    )
    p.close()


def test_portfolio_first_valid_policy_can_return_incomplete_result():
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    if not Loandra.is_available():
        pytest.skip("Loandra not available in this build")
    p = PortfolioSolver(
        [Loandra, UWrMaxSAT],
        formula=wcnf,
        per_solver_time_limit_s=5.0,
        overall_time_limit_s=8.0,
        selection_policy="first_valid",
    )
    ok = p.solve()
    assert ok is True
    assert is_feasible(p.get_status())
    assert p.get_model() is not None
    assert isinstance(p.get_cost(), int)
    p.close()


def test_portfolio_only_invalid_backends_reports_failure():
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    p = PortfolioSolver(
        [BadModelCostSolver],
        formula=wcnf,
        per_solver_time_limit_s=3.0,
        overall_time_limit_s=5.0,
        validate_model=True,
        recompute_cost_from_model=True,
        invalid_result_policy="warn_drop",
        verbose_invalid=False,
    )
    ok = p.solve()
    assert ok is False
    assert p.get_status() in (SolveStatus.ERROR, SolveStatus.INTERRUPTED)
    with pytest.raises(RuntimeError):
        _ = p.get_model()
    with pytest.raises(RuntimeError):
        _ = p.get_cost()
    details = p.last_run_details
    assert any(
        d.get("solver") == "BadModelCostSolver" and d.get("status") == "INVALID" for d in details
    )
    p.close()


def test_portfolio_rejects_contradictory_model_literals():
    wcnf = WCNF()
    wcnf.hard = [[1]]
    wcnf.nv = 1
    p = PortfolioSolver(
        [ContradictoryModelSolver],
        formula=wcnf,
        per_solver_time_limit_s=3.0,
        overall_time_limit_s=5.0,
        validate_model=True,
        recompute_cost_from_model=True,
        invalid_result_policy="drop",
        verbose_invalid=False,
    )

    assert not p.solve()
    assert p.get_status() in (SolveStatus.ERROR, SolveStatus.INTERRUPTED)
    assert any(d.get("status") == "INVALID" for d in p.last_run_details)
    p.close()


def test_portfolio_rejects_non_integer_model_literals():
    wcnf = WCNF()
    wcnf.hard = [[1]]
    wcnf.nv = 1
    p = PortfolioSolver(
        [NonIntegerModelSolver],
        formula=wcnf,
        per_solver_time_limit_s=3.0,
        overall_time_limit_s=5.0,
        validate_model=True,
        invalid_result_policy="drop",
        verbose_invalid=False,
    )

    assert not p.solve()
    assert any(d.get("status") == "INVALID" for d in p.last_run_details)
    p.close()


@pytest.mark.parametrize("raw_literal", [1.5, True, "1"])
def test_portfolio_rejects_non_integer_hard_literals(raw_literal):
    p = PortfolioSolver([BadModelCostSolver], max_workers=1)

    with pytest.raises((TypeError, ValueError)):
        p.add_clause([raw_literal])

    p.close()


def test_portfolio_invalid_policy_raise_raises():
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    p = PortfolioSolver(
        [BadModelCostSolver],
        formula=wcnf,
        per_solver_time_limit_s=3.0,
        overall_time_limit_s=5.0,
        validate_model=True,
        recompute_cost_from_model=True,
        invalid_result_policy="raise",
        verbose_invalid=False,
    )
    with pytest.raises(RuntimeError):
        p.solve()
    p.close()


def test_preset_discovery_is_deterministic_and_deduplicated():
    for preset in (CompletePortfolioSolver, IncompletePortfolioSolver, PerformancePortfolioSolver):
        classes = preset.discovered_solver_classes()
        assert classes, f"{preset.__name__} discovered no classes"
        keys = [_worker_solver_path_for_class(c) for c in classes]
        assert keys == sorted(keys)
        assert len(keys) == len(set(keys)), (
            f"{preset.__name__} contains duplicate effective workers"
        )


def test_performance_portfolio_max_workers_1_runs_on_real_data():
    wcnf = _load_small_wcnf("ram_k3_n9.ra1.wcnf")
    p = PerformancePortfolioSolver(
        formula=wcnf,
        per_solver_time_limit_s=4.0,
        overall_time_limit_s=10.0,
        max_workers=1,
        selection_policy="first_optimal_or_best_until_time_limit",
        # Keep runtime reasonable in partial/minimal builds.
        exclude=[BadModelCostSolver],
    )
    ok = p.solve()
    assert ok is True
    assert is_feasible(p.get_status())
    assert p.get_model() is not None
    assert isinstance(p.get_cost(), int)
    p.close()


def test_portfolio_replay_preserves_weight_overwrite_order_for_relaxation_literals():
    from hermax.core import RC2Reentrant

    p = PortfolioSolver([RC2Reentrant], max_workers=1, per_solver_time_limit_s=3.0)
    try:
        p.set_soft(-2, 3)
        p.add_soft_relaxed([1], 7, relax_var=2)  # replaces the earlier weight on -2
        p.set_soft(-1, 5)
        assert p.solve()
        assert p.get_cost() == 5
        assert 1 in p.get_model()
    finally:
        p.close()


def test_portfolio_serializes_the_current_formula_once_per_solve(monkeypatch):
    from hermax.core import RC2Reentrant
    from hermax.core.formula_journal import FormulaJournal

    pickled = []

    def reduce(journal, protocol):
        pickled.append(journal.hard_clauses.to_lists())
        return object.__reduce_ex__(journal, protocol)

    monkeypatch.setattr(FormulaJournal, "__reduce_ex__", reduce)
    # One worker at a time, so the first answer leaves another one unused.
    p = PortfolioSolver([RC2Reentrant, RC2Reentrant], max_workers=1)
    try:
        p.set_soft(1, 2)
        assert p.solve() and p.get_model() == [1]
        p.add_clause([-1])
        assert p.solve() and p.get_model() == [-1]
        assert p.get_cost() == 2
        assert pickled == [[], [[-1]]]
        assert p._pickled_formula is None
    finally:
        p.close()

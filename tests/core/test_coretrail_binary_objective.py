"""Regression tests for signed objectives and native C++ runtime isolation."""

import importlib.util
import shutil
import subprocess
import sys
import textwrap

import pytest
from pysat.examples.rc2 import RC2
from hermax.core.coretrail_py import CoreTrailSolver
from hermax.formula import WCNF
from hermax.model import Model


@pytest.mark.parametrize("coefficient", [-3, 1, 4])
@pytest.mark.parametrize("time_limit", [None, 3])
@pytest.mark.parametrize("route", ["rows", "packed", "native"])
def test_signed_four_bit_objective_raw(coefficient, time_limit, route):
    if not CoreTrailSolver.is_available():
        pytest.skip("CoreTrail native module unavailable")
    formula = WCNF()
    for clause in ([-1, -3, -4], [-2, -3, -4]):
        formula.append(clause)
    for i in range(4):
        formula.append([i + 1 if coefficient < 0 else -(i + 1)],
                       weight=abs(coefficient) * (1 << i))

    expected = -3 * coefficient if coefficient < 0 else 0
    with RC2(formula.to_pysat()) as reference:
        assert reference.compute() is not None
        assert reference.cost == expected

    if route == "native":
        from hermax.core import coretrail_native
        solver = coretrail_native.CoreTrail(
            formula, solver="g4", adapt=True, exhaust=True, minz=False,
            blo="div", trim=0, full_stratified=True, nohard=True,
        )
    else:
        solver = CoreTrailSolver()
        if route == "packed":
            solver.add_clauses(formula.hard)
        else:
            for clause in formula.hard:
                solver.add_clause(list(clause))
        for clause, weight in zip(formula.soft, formula.wght):
            solver.set_soft(clause[0], weight)
    try:
        assert solver.solve(time_limit=time_limit)
        assert solver.get_cost() == expected
        assignment = set(solver.get_model())
        assert sum(1 << i for i in range(4) if i + 1 in assignment) == (
            12 if coefficient < 0 else 0
        )
    finally:
        solver.close()


@pytest.mark.parametrize("eager", [False, True])
@pytest.mark.parametrize("coefficient", [-3, 1, 4])
def test_model_binary_objective_matches_raw_formula(eager, coefficient):
    m = Model()
    m.set_integer_binary_threshold(4)
    m.set_eager_compilation(eager)
    x = m.int("x", -5, 7)
    m.obj += coefficient * x
    formula = m.to_wcnf()
    # Canonicalize signed clauses but retain all multiplicities.
    assert sorted(tuple(sorted(c)) for c in formula.hard) == [
        (-4, -3, -2), (-4, -3, -1)
    ]
    assert sorted((c[0], w) for c, w in zip(formula.soft, formula.wght)) == sorted(
        (i + 1 if coefficient < 0 else -(i + 1), abs(coefficient) * (1 << i))
        for i in range(4)
    )
    assert m._objective_constant == (10 * coefficient if coefficient < 0 else -5 * coefficient)
    with RC2(formula.to_pysat()) as reference:
        assert reference.compute() is not None
        assert reference.cost + m._objective_constant == (
            7 * coefficient if coefficient < 0 else -5 * coefficient
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux static runtime linkage")
@pytest.mark.parametrize("module_name", [
    "hermax.core.coretrail_native", "hermax.core._aperture_native",
])
def test_native_cpp_runtime_symbols_are_private(module_name):
    spec = importlib.util.find_spec(module_name)
    if spec is None:
        pytest.skip(f"{module_name} unavailable")
    nm = shutil.which("nm")
    if nm is None:
        pytest.skip("nm unavailable")
    symbols = subprocess.check_output(
        [nm, "-D", "--defined-only", "-C", spec.origin], text=True,
    )
    assert f"PyInit_{module_name.rsplit('.', 1)[-1]}" in symbols
    # Exporting libstdc++ locale state from a private archive caused crashes
    # when independently linked C++ extensions were loaded in one process.
    assert "std::locale::" not in symbols
    assert "std::codecvt<" not in symbols
    assert "std::num_put<" not in symbols


@pytest.mark.parametrize("reverse", [False, True])
def test_coretrail_with_other_native_extensions(reverse):
    if not CoreTrailSolver.is_available():
        pytest.skip("CoreTrail unavailable")
    # Use a fresh process for each import order. A segfault is a test failure
    # rather than a crash of the pytest worker itself.
    script = textwrap.dedent("""
        import importlib
        import importlib.util
        import sys
        from types import SimpleNamespace

        names = ["pysolvers", "hermax.internal._pblib",
                 "hermax.internal._integer_sum_native", "hermax.core._aperture_native"]
        core_name = "hermax.core.coretrail_native"
        if sys.argv[1] == "1":
            names.insert(0, core_name)
        else:
            names.append(core_name)
        for name in names:
            if importlib.util.find_spec(name) is not None:
                importlib.import_module(name)
        module = importlib.import_module(core_name)
        formula = SimpleNamespace(
            nv=4, hard=[[-1, -3, -4], [-2, -3, -4]],
            soft=[[1], [2], [3], [4]], wght=[3, 6, 12, 24], atms=[],
        )
        solver = module.CoreTrail(
            formula, solver="g4", adapt=True, exhaust=True, minz=False,
            blo="div", trim=0, full_stratified=True, nohard=True,
        )
        try:
            assert solver.solve()
            assert solver.get_status() == 30
            assert solver.get_cost() == 9
            assert {3, 4}.issubset(set(solver.get_model()))
        finally:
            solver.close()
    """)
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", script, str(int(reverse))],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr

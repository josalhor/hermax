"""Regression checks for the Python C API migration, using rebuilt extensions."""

import importlib
import importlib.util

import pytest


SOLVERS = [
    ("_aperture_native", "Aperture"),
    ("openwbo", "OLL"),
    ("openwbo", "PartMSU3"),
    ("openwbo", "Auto"),
    ("openwbo_inc", "OpenWBOInc"),
    ("tt_openwbo_inc", "TTOpenWBOInc"),
    ("urmaxsat_py", "UWrMaxSAT"),
    ("urmaxsat_comp_py", "UWrMaxSAT"),
    ("cashwmaxsat", "CASHWMaxSAT"),
    ("wmaxcdcl", "WMaxCDCL"),
    ("spb_maxsat_c_fps", "SPBMaxSATCFPS"),
    ("nuwls_c_ibr", "NuWLSCIBR"),
    ("loandra", "Loandra"),
    ("maxhs_py", "MaxHS"),
    ("imaxhs_py", "IMaxHS"),
]


def native_type(module, name):
    fullname = "hermax.core." + module
    if importlib.util.find_spec(fullname) is None:
        pytest.skip(f"{fullname} is not included in this build")
    return getattr(importlib.import_module(fullname), name)


@pytest.mark.parametrize("module,name", SOLVERS)
@pytest.mark.parametrize("arguments", ["positional", "keyword"])
def test_native_constructors_reject_unknown_arguments(module, name, arguments):
    cls = native_type(module, name)
    with pytest.raises(TypeError):
        if arguments == "positional":
            cls(123)
        else:
            cls(unsupported_option=True)


@pytest.mark.parametrize("module,name", SOLVERS)
def test_native_clauses_reject_literal_that_cannot_be_negated(module, name):
    solver = native_type(module, name)()
    add = getattr(solver, "addClause", None) or solver.add_clause
    with pytest.raises((ValueError, OverflowError)):
        add([-(2**31)])


def test_integer_sum_state_counter_preserves_64_bit_weights():
    from hermax.internal import _integer_sum_native as native

    weights = [1, 3, 7]
    scale = 2**40
    expected = native.count_states(weights, 4, native.LEQ, 0)
    assert native.count_states([w * scale for w in weights], 4 * scale, native.LEQ, 0) == expected


@pytest.mark.parametrize(
    "module,name",
    [
        ("spb_maxsat_c_fps", "SPBMaxSATCFPS"),
        ("nuwls_c_ibr", "NuWLSCIBR"),
    ],
)
def test_incomplete_wrappers_hide_internal_relaxation_variables(module, name):
    native_type(module, name)
    from hermax.non_incremental import incomplete

    solver = getattr(incomplete, name)(default_time_limit=5)
    try:
        solver.add_clause([1])
        solver.add_soft_unit(-1, 3)
        assert solver.solve()
        assert solver.get_model() == [1]
        assert solver.get_cost() == 3
    finally:
        solver.close()


@pytest.mark.parametrize("module,name", SOLVERS)
def test_native_bulk_loading_rejects_unusable_input(module, name):
    from hermax.internal._clauses import Storage

    solver = native_type(module, name)()
    solver.load(2, Storage([[1, -2]]), {1: 1})
    with pytest.raises(TypeError):
        solver.load(0, [[1]], {})
    with pytest.raises(TypeError):
        solver.load(0, Storage(), [(1, 1)])
    with pytest.raises(OverflowError):
        solver.load(0, Storage([[2**40]]), {})
    with pytest.raises(OverflowError):
        solver.load(0, Storage(), {-(2**31): 1})
    with pytest.raises(ValueError):
        solver.load(0, Storage(), {1: 0})
    with pytest.raises(TypeError):
        solver.load(0, Storage(), {1: "1"})


@pytest.mark.parametrize("module,name", SOLVERS[:4] + SOLVERS[6:10])
def test_native_bulk_loading_solves_the_whole_formula(module, name):
    from hermax.internal._clauses import Storage

    solver = native_type(module, name)()
    solver.load(5, Storage([[1, 2], [-3]]), {-1: 1, 3: 1, 4: 1, -5: 1})
    assert solver.solve()
    model = solver.getModel(5)
    assert [abs(lit) for lit in model] == [1, 2, 3, 4, 5]
    assert {-1, 2, -3, 4, -5} == set(model)

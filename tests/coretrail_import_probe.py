"""Keep solver imports out of module scope so the probe controls their order."""

import faulthandler
import importlib
import importlib.util
from types import SimpleNamespace


def check_native_import_order(reverse):
    faulthandler.enable()
    names = [
        "pysolvers",
        "hermax.internal._pblib",
        "hermax.internal._integer_sum_native",
        "hermax.core._aperture_native",
    ]
    core_name = "hermax.core.coretrail_native"
    if reverse:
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
